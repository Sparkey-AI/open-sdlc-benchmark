#!/usr/bin/env python3
"""Compare local git repositories with the open SDLC benchmark. Everything is measured on this machine.

    python3 -E compare_repository.py --plan                  # say what would be measured and contacted
    python3 -E compare_repository.py                         # the current repository, report on stdout
    python3 -E compare_repository.py PATH PATH --out ~/benchmark-report.md
    python3 -E compare_repository.py --discover ~/code --plan    # every clone below a folder
    python3 -E compare_repository.py --discover ~/code --out ~/benchmark-report.html

Needs Python 3.9+ and git. The GitHub CLI (gh) is optional, for the pull-request metrics; lizard is
optional, for function complexity. -E makes Python ignore PYTHONPATH and similar variables, which could
otherwise load modules from an inspected repository before this script starts. (-I would also hide a lizard
installed with pip --user.)

What leaves the machine: nothing about your repositories, from this script. Its only requests are GETs
for the public files listed in BENCHMARK_FILES on BENCHMARK_HOST, with a fixed User-Agent and no query
string, through the HTTPS proxy if the environment sets one; --offline-benchmark DIR reads them from disk
and makes none. Pull-request metrics are read by your own gh from the host of the repository's remote,
github.com unless you pass --github-host; --no-pull-requests leaves gh out.

--discover finds clones by folder names on this machine. It follows no link and leaves out hidden, system and
dependency folders, and a clone whose .git leads outside the searched folders. --plan runs no program and
contacts nothing: it reads folder names, file sizes and dates, and the few small text files in .git that say
where a clone keeps its history and what its remote is. Only the run itself starts git, gh and a second Python.

What it does to the repositories: it reads git objects. It never checks out, builds, imports or runs
anything from them, runs no hook, filter or diff driver, downloads nothing into them, and writes only
the file named by --out.
"""

import os
import sys


def enclosing_repository(path):
    """The top folder of the repository ``path`` is in, found by its .git entry; else ``path`` itself."""
    start = folder = os.path.realpath(path)
    while not os.path.lexists(os.path.join(folder, ".git")):
        parent = os.path.dirname(folder)
        if parent == folder:
            return start
        folder = parent
    return folder


def is_inside(path, folders):
    """Whether ``path`` is one of ``folders`` or below one. All of them are real paths."""
    path = os.path.normcase(path)
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in map(os.path.normcase, folders))


def safe_import_path(entries, arguments):
    """``entries`` without the empty and relative ones and those in the current folder or a repository named in
    ``arguments``. This Python's own library and user site stay, even where they are below such a folder."""
    own = [os.path.join(os.path.realpath(prefix), lib) for prefix in (sys.prefix, sys.base_prefix)
           for lib in ("lib", "lib64", "Lib", "DLLs")]
    user_site = getattr(sys.modules.get("site"), "USER_SITE", None)
    own += [os.path.realpath(user_site)] if user_site else []
    named = [a for a in arguments if not a.startswith("-") and os.path.isdir(a)]
    folders = [enclosing_repository(f) for f in [os.getcwd(), *named]] + [os.path.realpath(os.getcwd())]
    folders = [f for f in folders if os.path.dirname(f) != f]
    return [e for e in entries if e and os.path.isabs(e)
            and (is_inside(os.path.realpath(e), own) or not is_inside(os.path.realpath(e), folders))]


if __name__ == "__main__":
    # Before any other import: a repository may hold a fnmatch.py. os and sys are loaded by then.
    sys.path[:] = safe_import_path(sys.path, sys.argv[1:])

import argparse
import concurrent.futures
import ast
import fnmatch
import hashlib
import html
import json
import math
import pathlib
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import warnings
from datetime import datetime, timedelta, timezone

VERSION = "0.3.0"  # the same as in the plugin manifests
USER_AGENT = f"sdlc-benchmark-compare/{VERSION}"
BENCHMARK_HOST = "research.sparkey.ai"
BENCHMARK_FILES = {
    "manifest": "manifest.json",
    "metrics": "benchmark/metrics.json",
    "method": "benchmark/method.json",
    "inspection": "benchmark/repository_inspection.json",
}
COHORT_FILE = "benchmark/cohorts/{}.json"
MAX_BENCHMARK_FILE_BYTES = 64 << 20
RETRY_SECONDS = 5
PAGE = "https://sparkey.ai/sdlc-benchmark/"
CONTACT_PAGE = "https://sparkey.ai/contact/?utm_source=sdlc-benchmark-skill"
CONTACT_EMAIL = "admin@sparkey.ai"
CONTACT_TITLE = "Want to go beyond open-source benchmarks?"
CONTACT_TEXT = ("Sparkey measures the same delivery and AI-adoption metrics across a company's own private repositories, "
                "teams and coding agents.")
API = f"https://{BENCHMARK_HOST}/v1"

PULL_REQUEST_METRICS = ("pr_count", "merge_rate", "cycle_time_hours", "pr_size_lines",
                        "time_to_first_review_hours", "changes_requested_rate")
NOT_ATTEMPTED = {
    "revert_rate": "the rule that links a revert to the pull request it reverts is not published",
    "agent_authored_share": "the list of agent markers is not published",
    "ai_assisted_share": "the list of AI tool markers is not published",
}
GH_PAGE_SIZES = (50, 25, 10)
GH_MIN_REMAINING = 200
GH_TIMEOUT_SECONDS = 120
GITHUB = "github.com"
FILE_ANALYSIS_SECONDS = 30

# Rules the benchmark applies but does not publish, restated here. Everything else (excluded paths, limits,
# CI, documentation and agent instruction files, windows, minimums) is read from the published method file.
# Per language: name, extensions, test-file patterns, (pattern, replacement) pairs that take the test affix
# off a file name, directories ignored when a test is matched to a source file, documentation-comment rule
# (None: no rule; "ast": Python), files that are neither source nor test, and whether complexity is measured.
_BLOCK_DOC = {"comment": r"^\s*(\*/|\*|/\*\*)", "skip": r"^\s*@", "block": r"/\*\*"}
_GO_DIRECTIVE = r"(?:[a-z0-9]+:[a-z0-9]|nolint\b|line |export |extern )"
LANGUAGES = [
    {"name": "Python", "ext": ".py .pyi",
     "tests": [r"(^|/)test_[^/]+\.py$", r"(^|/)[^/]+_test\.py$", r"(^|/)tests?/.+\.py$", r"(^|/)conftest\.py$"],
     "subject": [(r"^test_(.+)$", r"\1"), (r"^(.+)_test$", r"\1")], "test_dirs": "test tests testing",
     "docs": "ast", "neither": [r"(^|/)__init__\.py$", r"\.pyi$"]},
    {"name": "Go", "ext": ".go", "tests": [r"_test\.go$"], "subject": [(r"^(.+)_test$", r"\1")],
     "docs": {"public": r"^(func(\s+\([^)]*\))?\s+[A-Z]\w*|type\s+[A-Z]\w*\s)",
              "comment": r"^\s*//(?!" + _GO_DIRECTIVE + ")", "skip": r"^\s*//" + _GO_DIRECTIVE, "block": None}},
    {"name": "Rust", "ext": ".rs", "tests": [r"(^|/)tests/.+\.rs$", r"_test\.rs$"],
     "subject": [(r"^(.+)_test$", r"\1")], "test_dirs": "tests",
     "docs": {"public": r'^\s*pub\s+(async\s+|const\s+|unsafe\s+|extern\s+"[^"]*"\s+)*'
                        r"(fn|struct|enum|trait|type|union|mod)\s+\w",
              "comment": r"^\s*(///|//!|/\*\*|\*|\*/)", "skip": r"^\s*#\[", "block": r"/\*\*"}},
    {"name": "Java", "ext": ".java",
     "tests": [r"Tests?\.java$", r"(^|/)src/test/.+\.java$", r"(^|/)IT[^/]*\.java$"],
     "subject": [(r"^(.+)Tests?$", r"\1"), (r"^Test(.+)$", r"\1")], "test_dirs": "test",
     "docs": {"public": r"^\s*public\s+(?!.*=)(?:[\w<>\[\],.?]+\s+)*?"
                        r"(?:(?:class|interface|enum|record|@interface)\s|\w+\s*\()", **_BLOCK_DOC}},
    {"name": "Kotlin", "ext": ".kt",
     "tests": [r"Tests?\.kt$", r"(^|/)src/test/.+\.kt$", r"(^|/)src/[A-Za-z]*Test/.+\.kt$"],
     "subject": [(r"^(.+)Tests?$", r"\1")], "test_dirs": "test",
     "docs": {"public": r"^(?!\s*(private|internal|protected)\b)\s*(public\s+)?((open|abstract|data|sealed|enum|"
                        r"inline|value|suspend|override|operator|infix|tailrec|annotation|inner)\s+)*"
                        r"(fun|class|interface|object)\s+[\w<]", **_BLOCK_DOC}},
    {"name": "C#", "ext": ".cs", "tests": [r"Tests?\.cs$", r"(^|/)[^/]*\.Tests?/.+\.cs$"],
     "subject": [(r"^(.+)Tests?$", r"\1")],
     "docs": {"public": r"^\s*public\s+(?!.*=>?\s*[^>(]*;\s*$)(?:[\w<>\[\],.?]+\s+)*?"
                        r"(?:(?:class|interface|struct|enum|record)\s|\w+\s*[(<])",
              "comment": r"^\s*///", "skip": r"^\s*\[", "block": None}},
    {"name": "TypeScript/JavaScript", "ext": ".ts .tsx .mts .cts .js .jsx .mjs .cjs",
     "tests": [r"\.(test|spec)\.[cm]?[jt]sx?$", r"(^|/)__tests__/", r"(^|/)tests?/.+\.[cm]?[jt]sx?$", r"(^|/)e2e/"],
     "subject": [(r"^(.+)\.(test|spec)$", r"\1")], "test_dirs": "__tests__ test tests",
     "docs": {"public": r"^export\s+(default\s+)?(declare\s+)?(abstract\s+)?(async\s+)?(function\*?|class|interface|"
                        r"enum|type\s+\w+\s*(<[^=]*>)?\s*=|const\s+\w+\s*(:[^=]+)?=\s*(async\s+)?"
                        r"(\([^)]*\)|\w+)\s*(:[^=]+)?=>)", **_BLOCK_DOC}},
    {"name": "Ruby", "ext": ".rb",
     "tests": [r"_spec\.rb$", r"_test\.rb$", r"(^|/)spec/.+\.rb$", r"(^|/)test/.+\.rb$"],
     "subject": [(r"^(.+)_spec$", r"\1"), (r"^(.+)_test$", r"\1"), (r"^test_(.+)$", r"\1")], "test_dirs": "spec test"},
    {"name": "PHP", "ext": ".php", "tests": [r"Test\.php$", r"(^|/)tests?/.+\.php$"],
     "subject": [(r"^(.+)Test$", r"\1")], "test_dirs": "tests test"},
    {"name": "Swift", "ext": ".swift", "tests": [r"Tests?\.swift$", r"(^|/)[^/]*Tests/.+\.swift$"],
     "subject": [(r"^(.+)Tests?$", r"\1")]},
    {"name": "C/C++", "ext": ".c .cc .cpp .cxx .h .hh .hpp .hxx",
     "tests": [r"(^|/)[^/]*_test\.(c|cc|cpp|cxx)$", r"(^|/)test_[^/]+\.(c|cc|cpp|cxx)$",
               r"(^|/)[^/]*_unittest\.(cc|cpp)$", r"(^|/)tests?/.+\.(c|cc|cpp|cxx|h|hpp)$"],
     "subject": [(r"^(.+)_(unit)?test$", r"\1"), (r"^test_(.+)$", r"\1")], "test_dirs": "test tests"},
    {"name": "Dart", "ext": ".dart", "tests": [r"_test\.dart$"], "subject": [(r"^(.+)_test$", r"\1")],
     "test_dirs": "test"},
    {"name": "Elixir", "ext": ".ex .exs", "tests": [r"_test\.exs$"], "subject": [(r"^(.+)_test$", r"\1")],
     "test_dirs": "test", "complexity": False},
    {"name": "Scala", "ext": ".scala", "tests": [r"(Test|Spec|Suite)\.scala$", r"(^|/)src/test/.+\.scala$"],
     "subject": [(r"^(.+)(Test|Spec|Suite)$", r"\1")], "test_dirs": "test"},
]
# Instruction files the benchmark also counts below the root, in any folder.
ANYWHERE_AGENT_FILES = ("agents_md", "claude_md", "gemini_md")
# Only to pick the benchmark's language group when neither --language nor GitHub names the language.
LANGUAGE_GROUP_BY_EXTENSION = {
    ".py": "Python", ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin", ".cs": "C#",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript",
    ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".rb": "Ruby",
    ".php": "PHP", ".swift": "Swift", ".c": "C", ".cc": "C++", ".cpp": "C++", ".cxx": "C++", ".dart": "Dart",
    ".ex": "Elixir", ".exs": "Elixir", ".scala": "Scala", ".jl": "Julia", ".sh": "Shell",
}
STAR_BANDS = ((100, "<100"), (1000, "100-999"), (10000, "1k-9k"), (math.inf, "10k+"))


class CompareError(Exception):
    """A message for the user."""


def clean(text):
    """One printable line: names from a repository may hold control characters or undecodable bytes."""
    text = str(text).encode("utf-8", "replace").decode("utf-8")
    return "".join(c if c.isprintable() else " " for c in text)


QUOTE_OPEN, QUOTE_CLOSE = "\ue000", "\ue001"


def quoted(text):
    """Text that comes from a repository, marked so that every report format shows it as inert literal text."""
    text = clean(text).strip()
    return QUOTE_OPEN + (text if len(text) <= 200 else text[:200] + "...") + QUOTE_CLOSE


def render(text, plain, literal):
    """``text`` with its quoted parts passed through ``literal`` and the rest through ``plain``."""
    parts = re.split(f"{QUOTE_OPEN}(.*?){QUOTE_CLOSE}", str(text))
    return "".join(literal(clean(p)) if i % 2 else plain(clean(p)) for i, p in enumerate(parts))


def unquoted(value):
    """``value`` with the marks taken out, for JSON and drawings."""
    if isinstance(value, dict):
        return {k: unquoted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unquoted(v) for v in value]
    return value.replace(QUOTE_OPEN, "").replace(QUOTE_CLOSE, "") if isinstance(value, str) else value


def for_terminal(message):
    """One line for the terminal, with the text that comes from a repository between backticks."""
    return render(message, str, lambda text: "`" + text.replace("`", "'") + "`")


def log(message):
    print(for_terminal(message), file=sys.stderr, flush=True)


# --- the benchmark --------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could lead to another host, so none is followed."""

    def redirect_request(self, *args, **kwargs):
        return None


def fetch_benchmark_file(path):
    """The only network request this script makes: a GET for one public file."""
    request = urllib.request.Request(f"{API}/{path}", headers={"User-Agent": USER_AGENT})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=60) as response:
        data = response.read(MAX_BENCHMARK_FILE_BYTES + 1)
    if len(data) > MAX_BENCHMARK_FILE_BYTES:
        raise CompareError(f"{path} is larger than expected")
    return data


class MixedEdition(CompareError):
    pass


class Benchmark:
    def __init__(self, cohort, offline_dir=None):
        self.offline_dir = offline_dir
        try:
            self._load_edition(cohort)
        except (ValueError, KeyError, TypeError) as error:
            raise CompareError(f"the benchmark files are not in the expected form: {error!r}") from None
        except MixedEdition as error:
            if offline_dir:
                raise
            log(f"{error}; trying once more")  # a new edition may have been published in between
            time.sleep(RETRY_SECONDS)
            self._load_edition(cohort)

    def _load_edition(self, cohort):
        """Every file of one edition, each checked against the manifest's SHA-256."""
        self.manifest = json.loads(self._read(BENCHMARK_FILES["manifest"]))
        self.hashes = {f["path"]: f["sha256"] for f in self.manifest.get("files", [])}
        for name, path in BENCHMARK_FILES.items():
            if name != "manifest":
                setattr(self, name, self._load(path))
        if self.method.get("edition") != self.manifest["edition"]:
            raise MixedEdition("the benchmark files come from different editions")
        inspection_method = self.method.get("repository_inspection")
        if not inspection_method:
            raise CompareError("the benchmark's method file has no repository inspection rules")
        self.inspection_method = inspection_method
        self.limits = inspection_method["limits"]
        # The cohort name goes into a URL, so only a name the benchmark itself lists is accepted.
        cohorts = ["all", *self.method["cohorts"]]
        if cohort not in cohorts:
            raise CompareError(f"unknown cohort; the benchmark has: {', '.join(cohorts)}")
        self.cohort = cohort
        self.pull_requests = next((row for row in self._load(COHORT_FILE.format(cohort))["whole_period"]
                                   if row["author_class"] == "any"), None)
        self.definitions = {m["id"]: m for m in self.metrics["metrics"]}

    def _read(self, path):
        try:
            if self.offline_dir:
                return pathlib.Path(self.offline_dir, *path.split("/")).read_bytes()
            return fetch_benchmark_file(path)
        except OSError as error:  # URLError is an OSError
            raise CompareError(f"could not read the benchmark file {path}: {error}") from None

    def _load(self, path):
        data = self._read(path)
        if hashlib.sha256(data).hexdigest() != self.hashes.get(path):
            raise MixedEdition(f"the benchmark file {path} does not match the edition's manifest")
        return json.loads(data)

    def cell(self, segment, value):
        return next((c for c in self.inspection["cells"] if c["segment"] == segment and c["value"] == value), None)


# --- programs -------------------------------------------------------------------------------------


class Children:
    """The programs this run has started, each in its own process group, so that none outlives it."""

    running, stopping, unfinished = set(), False, None

    @classmethod
    def start(cls, command, **options):
        if os.name == "posix":
            options["start_new_session"] = True
        process = subprocess.Popen(command, **options)
        cls.running.add(process)
        if cls.stopping:
            cls.kill(process)
        return process

    @staticmethod
    def kill(process):
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except OSError:  # it has ended
            pass

    @classmethod
    def finish(cls, process):
        """End ``process`` if it still runs, and forget it."""
        if process.poll() is None:
            cls.kill(process)
            process.wait()
        cls.running.discard(process)

    @classmethod
    def run(cls, command, timeout, stdout=subprocess.PIPE, **options):
        """As subprocess.run, with its output captured."""
        process = cls.start(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE, **options)
        try:
            out, err = process.communicate(timeout=timeout)
            return subprocess.CompletedProcess(command, process.returncode, out, err)
        finally:
            cls.finish(process)
            for pipe in (process.stdout, process.stderr):
                if pipe:
                    pipe.close()

    @classmethod
    def stop_all(cls, number, _frame):
        """Signal handler: end every child and leave at once, without a half-written report behind."""
        cls.stopping = True
        for process in list(cls.running):
            cls.kill(process)
        if cls.unfinished:
            try:
                os.unlink(cls.unfinished)
            except OSError:
                pass
        os.write(2, b"stopped\n")
        os._exit(128 + number)


class Programs:
    """git and gh, each looked up once, never in the current folder, the repository around it or an inspected one."""

    def __init__(self, folders):
        """``folders``: real paths of the repositories."""
        here = os.path.realpath(os.getcwd())
        around = enclosing_repository(here)
        folders = [*folders, *([around] if os.path.lexists(os.path.join(around, ".git")) else [])]
        self.path = [e for e in os.environ.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(e)
                     and os.path.realpath(e) != here and not is_inside(os.path.realpath(e), folders)]
        self.git, self.gh = self._find("git"), self._find("gh")

    def _find(self, name):
        # Not shutil.which: on Windows it looks in the current folder first.
        for folder in self.path:
            program = os.path.join(folder, name + (".exe" if os.name == "nt" else ""))
            if os.path.isfile(program) and os.access(program, os.X_OK):
                return program
        return None

    def environment(self, without=(), **extra):
        """The environment for a child process; variables starting with one of ``without`` are left out."""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(tuple(without))}
        env.update(extra, PATH=os.pathsep.join(self.path))
        return env


# --- git, read-only -------------------------------------------------------------------------------


# Settings that override the repository's own .git/config, so nothing it names is run or changes a figure.
_GIT_OPTIONS = [
    "--no-pager", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
    "-c", "core.attributesFile=/dev/null", "-c", "log.showSignature=false", "-c", "blame.ignoreRevsFile=",
    "-c", "mailmap.file=", "-c", "diff.algorithm=default", "-c", "diff.renameLimit=1000", "-c", "gc.auto=0",
    "-c", "maintenance.auto=false", "-c", "protocol.allow=never",
]


class GitError(Exception):
    pass


OUT_OF_TIME = "the time budget of this repository ran out (--repository-seconds)"


GIT_ENVIRONMENT = {
    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "none",  # beats any protocol.*.allow in the repository's own configuration
    "GIT_LITERAL_PATHSPECS": "1", "GIT_ATTR_NOSYSTEM": "1", "LC_ALL": "C",
}


class Git:
    """Read-only git on one repository. No transport is allowed, so git cannot reach the network either.

    Commands run inside the git directory with that directory as the work tree and no index, so the
    .gitattributes files of the repository play no part, as in the benchmark's clone without a checkout.
    The git directory's own info/attributes file cannot be switched off: see ``own_attributes``.
    """

    def __init__(self, path, programs, big_file_mb=4, timeout=300):
        self.programs = programs
        try:
            # The ceiling keeps git from walking up to another repository when this .git is not a valid one.
            ceiling = os.path.dirname(enclosing_repository(path))
            found = Children.run([programs.git, *_GIT_OPTIONS, "rev-parse", "--absolute-git-dir"], 30, cwd=path,
                                 env=programs.environment(["GIT_"], **GIT_ENVIRONMENT, GIT_CEILING_DIRECTORIES=ceiling))
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CompareError(f"cannot open the folder with git: {quoted(error)}") from None
        if found.returncode:
            raise CompareError("not a git repository, or git refuses to read it: "
                               + quoted(found.stderr.decode("utf-8", "replace")))
        self.dir = os.fsdecode(found.stdout.rstrip(b"\r\n"))
        self.timeout = timeout
        self.deadline = math.inf  # the end of this repository's time budget, on the monotonic clock
        self.options = [*_GIT_OPTIONS, "-c", f"core.bigFileThreshold={int(big_file_mb)}m"]
        self.env = programs.environment(
            ["GIT_"], **GIT_ENVIRONMENT, GIT_DIR=self.dir, GIT_WORK_TREE=self.dir, GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull, GIT_INDEX_FILE=os.path.join(self.dir, "no-index"))
        common = self.text("rev-parse", "--git-common-dir")
        self.common_dir = os.path.join(self.dir, common)
        self.partial = bool(self.text("config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$",
                                      ok=(0, 1)))
        try:
            with open(os.path.join(self.common_dir, "shallow"), encoding="ascii") as handle:
                self.shallow = {line.strip() for line in handle if line.strip()}
        except FileNotFoundError:
            self.shallow = set()

    def out_of_time(self):
        return time.monotonic() >= self.deadline

    def own_attributes(self):
        """Whether attributes set in the git directory itself could change what a diff counts."""
        for path in (os.path.join(self.common_dir, "info", "attributes"), os.path.join(self.dir, ".gitattributes")):
            try:
                with open(path, "rb") as handle:
                    if any(line.strip() and not line.lstrip().startswith(b"#") for line in handle):
                        return True
            except FileNotFoundError:
                pass
        return False

    def popen(self, args, **kwargs):
        return Children.start([self.programs.git, *self.options, *args], cwd=self.dir, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kwargs)

    def records(self, *args, sep=b"\n", timeout=None, ok=(0,)):
        """git's output split on ``sep``, as it is produced, under a time limit."""
        if self.out_of_time():
            raise GitError(OUT_OF_TIME)
        timeout = min(timeout or self.timeout, self.deadline - time.monotonic())
        process = self.popen(args, stdin=subprocess.DEVNULL)
        timed_out = threading.Event()
        timer = threading.Timer(timeout, lambda: (timed_out.set(), Children.kill(process)))
        timer.daemon = True
        timer.start()
        try:
            rest = b""
            while True:
                chunk = process.stdout.read1(1 << 16)
                if not chunk:
                    break
                *whole, rest = (rest + chunk).split(sep)
                yield from whole
            if rest:
                yield rest
            code = process.wait()
        finally:
            timer.cancel()
            Children.finish(process)
            process.stdout.close()
        if timed_out.is_set():
            raise GitError(OUT_OF_TIME if self.out_of_time() else f"git {args[0]} took longer than {timeout:.0f} s")
        if code not in ok:
            hint = " (this is a partial clone, and missing contents are not downloaded)" if self.partial else ""
            raise GitError(f"git {args[0]} failed{hint}")

    def text(self, *args, ok=(0,)):
        return b"\n".join(self.records(*args, ok=ok)).decode("utf-8", "surrogateescape").strip()

    def contents(self, shas):
        """The content of each blob in turn (None when it is not in the clone)."""
        process = self.popen(["cat-file", "--batch"], stdin=subprocess.PIPE)
        try:
            for sha in shas:
                if self.out_of_time():
                    raise GitError(OUT_OF_TIME)
                timer = threading.Timer(min(self.timeout, self.deadline - time.monotonic()), Children.kill, [process])
                timer.daemon = True
                timer.start()
                try:
                    process.stdin.write(sha.encode("ascii") + b"\n")
                    process.stdin.flush()
                    header = process.stdout.readline().split()
                    if len(header) == 2 and header[1] == b"missing":
                        data = None
                    elif len(header) == 3:
                        size = int(header[2])
                        data = process.stdout.read(size + 1)[:size]
                    else:
                        raise GitError("git cat-file failed")
                except OSError as error:
                    raise GitError(f"git cat-file failed: {error}") from None
                finally:
                    timer.cancel()
                yield data
        finally:
            Children.finish(process)
            process.stdout.close()
            try:
                process.stdin.close()
            except OSError:
                pass

    def resolve(self, ref=None):
        """(name, commit, note) to measure: ``ref``, else the remote's default branch as last fetched, else HEAD."""
        if ref is not None and ref.startswith("-"):
            raise CompareError("--ref cannot start with a dash")
        for candidate in [ref] if ref else ["refs/remotes/origin/HEAD", "HEAD"]:
            commit = self.text("rev-parse", "--verify", "--quiet", candidate + "^{commit}", ok=(0, 1, 128))
            if commit:
                name = self.text("rev-parse", "--abbrev-ref", candidate, ok=(0, 128)) or candidate
                note = None if ref or candidate != "HEAD" else (
                    f"This clone does not record the remote's default branch (origin/HEAD), so {quoted(name)}, the "
                    "checked-out commit, was measured. The benchmark measures default branches: pass --ref, or run "
                    "git remote set-head origin --auto, if that is another branch.")
                return name, commit, note
        raise CompareError(f"no commit found for {quoted(ref)}" if ref else "the repository has no commit")

    def remote(self):
        """(host, owner/name) of the origin remote (or the first one), read from its URL; None otherwise.
        The URL itself is never shown: it may hold a credential."""
        names = self.text("remote").split("\n")
        name = "origin" if "origin" in names else names[0]
        if not name:
            return None
        return parse_remote(self.text("config", "--get", f"remote.{name}.url", ok=(0, 1)).split("\n")[0])


def small_text(path):
    """The start of a small text file, "" when it cannot be read as one. Never through a link."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ""
        with open(path, "rb") as handle:
            return handle.read(1 << 20).decode("utf-8", "replace")
    except OSError:
        return ""


class GitFiles:
    """What the plan knows of a clone from its files alone, without running git."""

    def __init__(self, path):
        self.path = path
        entry = os.path.join(path, ".git")
        pointer = re.match(r"gitdir: ([^\r\n]+)", small_text(entry))
        self.dir = os.path.join(path, pointer.group(1)) if pointer else entry if os.path.isdir(entry) else path
        common = small_text(os.path.join(self.dir, "commondir")).strip()
        self.common_dir = os.path.realpath(os.path.join(self.dir, common))
        self.dir = os.path.realpath(self.dir)

    def usable(self):
        return all(os.path.lexists(os.path.join(self.common_dir, name)) for name in ("HEAD", "objects"))

    def remote(self):
        """The same answer as Git.remote for a plain configuration."""
        urls, name = {}, None
        for line in small_text(os.path.join(self.common_dir, "config")).splitlines():
            section = re.match(r'\s*\[\s*([\w.-]+)(?:\s+"([^"]*)")?\s*\]', line)
            if section:
                name = section.group(2) if section.group(1).lower() == "remote" else None
                continue
            url = re.match(r'\s*url\s*=\s*"?([^"\s]+)', line, re.I)
            if name and url:
                urls.setdefault(name, url.group(1))
        url = urls.get("origin") or next(iter(sorted(urls.items())), (None, None))[1]
        return parse_remote(url) if url else None

    def last_used(self):
        """When git last wrote here, by file dates; dates in the future do not count."""
        times, now = [0], time.time()
        for name in ("HEAD", "FETCH_HEAD", "logs/HEAD", "index"):
            try:
                times.append(int(os.lstat(os.path.join(self.dir, name)).st_mtime))
            except OSError:
                pass
        return max(t for t in times if t <= now)

    def leads_outside(self, folders):
        return leads_outside(self.dir, self.common_dir, folders)


def leads_outside(git_dir, common_dir, folders):
    """Whether a clone keeps its history anywhere but below ``folders``: through a .git file, a commondir, a link
    or borrowed objects. Such a .git could make this script measure a repository nobody named."""
    objects = os.path.join(common_dir, "objects")
    places = [git_dir, common_dir, objects, *(os.path.join(common_dir, n) for n in ("HEAD", "refs", "packed-refs"))]
    for folder in (objects, os.path.join(objects, "pack")):
        try:
            with os.scandir(folder) as listing:
                places += [entry.path for entry in listing if entry.is_symlink()]
        except OSError:
            pass
    places += [os.path.join(objects, line) for line in
               small_text(os.path.join(objects, "info", "alternates")).splitlines() if line and line[0] != "#"]
    return not all(is_inside(os.path.realpath(place), folders) for place in places)


def parse_remote(url):
    """(host, owner/name) of a URL or of git@host:owner/name. A host needs a dot, so an SSH alias, a Windows
    path or a local folder is not taken for one."""
    match = (re.match(r"^(?:https?|ssh|git)://(?:[^@/]*@)?([\w.-]+)(?::\d+)?/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
             or re.match(r"^[\w.-]+@([\w.-]+):/?([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url))
    if not match:
        return None
    host = match.group(1).lower()
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", host):
        return None
    return {"ssh.github.com": GITHUB, "www.github.com": GITHUB}.get(host, host), match.group(2)


# --- code-level metrics ---------------------------------------------------------------------------


class Language:
    def __init__(self, entry):
        self.name = entry["name"]
        self.extensions = entry["ext"].split()
        self.tests = [re.compile(p) for p in entry["tests"]]
        self.subject_rules = [(re.compile(p), r) for p, r in entry["subject"]]
        self.test_dirs = set(entry.get("test_dirs", "").split())
        self.neither = [re.compile(p) for p in entry.get("neither", [])]
        self.complexity = entry.get("complexity", True)
        docs = entry.get("docs")
        self.docs = {k: re.compile(v) if v else None for k, v in docs.items()} if isinstance(docs, dict) else docs

    def is_test(self, path):
        return any(p.search(path) for p in self.tests)

    def is_neither(self, path):
        return any(p.search(path) for p in self.neither)

    def subject(self, stem):
        for pattern, replacement in self.subject_rules:
            if pattern.match(stem):
                return pattern.sub(replacement, stem)
        return None


LANGUAGE_BY_EXTENSION = {ext: lang for lang in map(Language, LANGUAGES) for ext in lang.extensions}


def suffix(path):
    return pathlib.PurePosixPath(path).suffix.lower()


def sampling_order(path):
    """The benchmark's fixed pseudo-random file order, used where it caps the number of files."""
    return hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()


class Exclusions:
    """Patterns are matched without regard to case; one without a slash matches the file name."""

    def __init__(self, patterns):
        compiled = [("/" in p, re.compile(fnmatch.translate(p.lower()))) for p in patterns]
        self.by_path = [p for has_slash, p in compiled if has_slash]
        self.by_name = [p for has_slash, p in compiled if not has_slash]

    def __contains__(self, path):
        path = path.lower()
        name = path.rsplit("/", 1)[-1]
        return any(p.match(path) for p in self.by_path) or any(p.match(name) for p in self.by_name)


class Result:
    """Values, the sample behind each and, for the rest, the reason a metric was not computed."""

    def __init__(self):
        self.values, self.samples, self.reasons, self.unplaced, self.notes = {}, {}, {}, {}, []

    def set(self, metric, value, sample):
        self.values[metric], self.samples[metric] = value, sample

    def skip(self, metrics, reason):
        for metric in metrics:
            self.reasons[metric] = reason


def count(number, noun):
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def list_files(git, commit):
    """{path: (blob, size)} of the regular files at ``commit``; symlinks and submodules are left out.
    A size is None when the object is missing, and in a partial clone, where asking would mean downloading."""
    files = {}
    args = ["ls-tree", "-r", "-z", "--full-tree"] + ([] if git.partial else ["--long"]) + [commit]
    for record in git.records(*args, sep=b"\0"):
        meta, _, path = record.partition(b"\t")
        fields = meta.split()
        if fields and fields[0] in (b"100644", b"100755"):
            size = int(fields[3]) if len(fields) > 3 and fields[3].isdigit() else None  # BAD: object missing
            files[path.decode("utf-8", "surrogateescape")] = (fields[2].decode("ascii"), size)
    return files


def measure_presence(files, method, result):
    # The benchmark matches these lists without regard to case.
    paths = [p.lower() for p in files]
    exact = set(paths)
    names = {p.rsplit("/", 1)[-1] for p in paths}

    def found(wanted, anywhere=False):
        for want in (w.lower() for w in wanted):
            if want.endswith("/"):
                if any(p.startswith(want) for p in paths):
                    return True
            elif want in exact or (anywhere and "/" not in want and want in names):
                return True
        return False

    documentation = method["documentation_files"]
    sample = count(len(files), "file") + " listed"
    for metric, value in {
        "agent_instructions_present": any(found(e["paths"], e["id"] in ANYWHERE_AGENT_FILES)
                                          for e in method["agent_instruction_files"]),
        "ci_config_present": any(found(e["paths"]) for e in method["ci_systems"]),
        "readme_present": found(documentation["readme"]),
        "contributing_present": found(documentation["contributing"]),
        "docs_directory_present": found(documentation["docs_directory"]),
    }.items():
        result.set(metric, value, sample)


def match_tests(sources, tests):
    """The source files that some test file names. Both arguments are {Language: [path]}."""
    matched = set()
    for lang, test_files in tests.items():
        by_stem = {}
        for path in sources.get(lang, []):
            by_stem.setdefault(pathlib.PurePosixPath(path).stem.lower(), []).append(path)
        for test in map(pathlib.PurePosixPath, test_files):
            subject = lang.subject(test.stem)
            candidates = by_stem.get(subject.lower(), []) if subject else []
            if len(candidates) <= 1:
                matched.update(candidates)
                continue
            # Several source files share the name: keep those whose folders end like the test's.
            test_dirs = [d for d in test.parent.parts if d not in lang.test_dirs]

            def shared_tail(path):
                shared = 0
                for a, b in zip(reversed(pathlib.PurePosixPath(path).parent.parts), reversed(test_dirs)):
                    if a != b:
                        break
                    shared += 1
                return shared

            best = max(map(shared_tail, candidates))
            if best:
                matched.update(c for c in candidates if shared_tail(c) == best)
    return matched


def python_definitions(text):
    """(public definitions, documented ones, annotation slots, annotated ones), or None if it does not parse.
    The source is parsed and never executed."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    totals = [0, 0, 0, 0]

    def visit(body, in_class):
        for node in body:
            is_class = isinstance(node, ast.ClassDef)
            if not is_class and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_"):
                continue
            totals[0] += 1
            totals[1] += ast.get_docstring(node, clean=False) is not None
            if is_class:
                visit(node.body, True)
                continue
            arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            if in_class and arguments and arguments[0].arg in ("self", "cls"):
                arguments = arguments[1:]
            arguments += [a for a in (node.args.vararg, node.args.kwarg) if a is not None]
            totals[2] += len(arguments) + 1
            totals[3] += sum(a.annotation is not None for a in arguments) + (node.returns is not None)

    visit(tree.body, False)
    return tuple(totals)


def documented_declarations(text, docs, limits):
    """(public declarations, those with a documentation comment directly above) by the language's line rules."""
    lines = text.splitlines()
    public = documented = 0
    for i, line in enumerate(lines):
        if len(line) > limits["line_rule_max_line_chars"] or not docs["public"].search(line):
            continue
        public += 1
        above = i - 1
        while above >= 0 and docs["skip"].search(lines[above]):
            above -= 1
        if above < 0 or not docs["comment"].search(lines[above]):
            continue
        if docs["block"] and "*/" in lines[above]:
            # The block has to open with /**, not /*.
            first = max(0, above - limits["block_comment_lookback_lines"] + 1)
            opening = next((lines[k] for k in range(above, first - 1, -1) if "/*" in lines[k]), "")
            if not docs["block"].search(opening):
                continue
        documented += 1
    return public, documented


def analysis_worker():
    """Child process: parse one file per request, so that one that hangs or crashes a parser can be given up."""
    replies, sys.stdout = sys.stdout, sys.stderr
    try:
        import lizard
        from lizard_languages import get_reader_for
        analyzer = lizard.FileAnalyzer(lizard.get_extensions([]))
        version = str(getattr(lizard, "version", ""))
    except Exception:  # an installation that does not import counts as not installed
        version = analyzer = None
    print(json.dumps({"lizard": version}), file=replies, flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        path, text = request["path"], request["text"]
        docs = LANGUAGE_BY_EXTENSION[suffix(path)].docs
        reply = {"docs": None, "complexity": None}
        if request["docs"]:
            reply["docs"] = (python_definitions(text) if docs == "ast"
                             else [*documented_declarations(text, docs, request["limits"]), 0, 0])
        if request["complexity"] and analyzer and get_reader_for(path) is not None:
            try:
                reply["complexity"] = [f.cyclomatic_complexity
                                       for f in analyzer.analyze_source_code(path, text).function_list]
            except Exception:  # a file lizard cannot parse is left out, as in the benchmark
                reply["complexity"] = []
        print(json.dumps(reply), file=replies, flush=True)


class Analysis:
    """The worker process and its restarts. ``lizard`` is the installed version, or None."""

    def __init__(self, programs, folders):
        script = globals().get("__file__")
        self.available = bool(script and os.path.isfile(script) and sys.executable)
        self.lizard = self.process = None
        if self.available:
            script = os.path.abspath(script)
            # The folders are named so that the worker, too, imports nothing from them.
            self.command = [sys.executable, "-E", *(["-s"] if sys.flags.no_user_site else []), script, WORKER_OPTION,
                            *folders]
            self.options = {"cwd": os.path.dirname(script), "env": programs.environment()}
            self.start()

    def start(self):
        self.process = Children.start(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, **self.options)
        ready = self.exchange(None)
        self.available = ready is not None
        self.lizard = ready["lizard"] if ready else None

    def exchange(self, request):
        """The worker's answer, or None when it ran out of time or ended."""
        timer = threading.Timer(FILE_ANALYSIS_SECONDS, Children.kill, [self.process])
        timer.daemon = True
        timer.start()
        try:
            if request is not None:
                self.process.stdin.write(json.dumps(request).encode("ascii") + b"\n")
                self.process.stdin.flush()
            return json.loads(self.process.stdout.readline() or b"null")
        except (OSError, ValueError):
            return None
        finally:
            timer.cancel()

    def file(self, path, text, docs, complexity, limits):
        """{"docs", "complexity"} of one file, or None when it was given up."""
        limits = {k: limits[k] for k in ("line_rule_max_line_chars", "block_comment_lookback_lines")}
        reply = self.exchange({"path": path, "text": text, "docs": docs, "complexity": complexity, "limits": limits})
        if reply is None:
            self.close()
            self.start()
        return reply

    def close(self):
        if self.process:
            Children.finish(self.process)
            for pipe in (self.process.stdin, self.process.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
            self.process = None


WORKER_OPTION = "--analysis-worker"
CONTENT_METRICS = ("static_test_file_share", "test_code_line_ratio", "doc_comment_coverage",
                   "type_annotation_coverage", "mean_function_complexity", "high_complexity_function_share")
DOCUMENTATION_METRICS, COMPLEXITY_METRICS = CONTENT_METRICS[2:4], CONTENT_METRICS[4:]


def measure_contents(git, files, excluded, limits, analysis, result):
    """Tests, documentation, annotations and complexity, reading each source file once."""
    if git.partial:
        result.skip(CONTENT_METRICS, "this is a partial clone, and missing file contents are not downloaded")
        return
    if any(size is None for _, size in files.values()):
        result.skip(CONTENT_METRICS, "some file contents are missing from the clone")
        return
    kept, total_bytes = [], 0
    for path in sorted((p for p, (_, size) in files.items()
                        if size <= limits["max_file_bytes"] and p not in excluded), key=sampling_order):
        total_bytes += files[path][1]
        if len(kept) >= limits["max_materialized_files"] or total_bytes > limits["max_materialized_bytes"]:
            result.notes.append("Very large repository: file metrics rest on the benchmark's capped sample of files.")
            break
        kept.append(path)

    sources, tests, doc_files, complexity_files = {}, {}, {}, []
    for path in kept:  # already in sampling order
        lang = LANGUAGE_BY_EXTENSION.get(suffix(path))
        if lang is None:
            continue
        if lang.is_test(path):
            tests.setdefault(lang, []).append(path)
            continue
        if not lang.is_neither(path):
            sources.setdefault(lang, []).append(path)
            if lang.docs:
                doc_files.setdefault(lang, []).append(path)
        if lang.complexity:
            complexity_files.append(path)
    doc_sample = {p for paths in doc_files.values() for p in paths[:limits["doc_max_files_per_language"]]}
    complexity_sample = set(complexity_files[:limits["complexity_max_files"]])
    source_files = {p for paths in sources.values() for p in paths}
    test_files = {p for paths in tests.values() for p in paths}

    source_lines = test_lines = public = documented = slots = annotated = 0
    functions = complexity = complex_functions = complexity_read = 0
    unparsed, given_up, seconds = 0, 0, 0.0
    wanted = sorted(source_files | test_files | complexity_sample)
    for path, data in zip(wanted, git.contents(files[p][0] for p in wanted)):
        if data is None:
            raise GitError("a file's content is missing from the clone")
        if b"\0" in data[:8192]:
            continue
        if path in source_files or path in test_files:
            lines = sum(1 for line in data.splitlines() if line.strip())
            if path in test_files:
                test_lines += lines
            else:
                source_lines += lines
        needs_docs, needs_complexity = path in doc_sample, bool(analysis.lizard) and path in complexity_sample
        if not (needs_docs or needs_complexity):
            continue
        if not analysis.available or seconds > limits["analysis_timeout_seconds"]:
            continue  # the lines of the other files still count
        started = time.monotonic()
        # No file is above the published size limit (max_file_bytes): larger ones were left out by size.
        reply = analysis.file(path, data.decode("utf-8", "replace"), needs_docs, needs_complexity, limits)
        seconds += time.monotonic() - started
        if reply is None:
            given_up += 1
            continue
        if reply["docs"]:
            public, documented = public + reply["docs"][0], documented + reply["docs"][1]
            slots, annotated = slots + reply["docs"][2], annotated + reply["docs"][3]
        elif needs_docs:
            unparsed += 1
        if reply["complexity"] is not None:
            complexity_read += 1
            functions += len(reply["complexity"])
            complexity += sum(reply["complexity"])
            complex_functions += sum(n > limits["high_complexity_threshold"] for n in reply["complexity"])
    if given_up:
        result.notes.append(f"{count(given_up, 'file')} took too long or crashed the parser, and left out of "
                            "documentation, annotation and complexity figures.")

    minimum = limits["test_coverage_min_source_files"]
    if len(source_files) < minimum:
        result.skip(CONTENT_METRICS[:2], f"{count(len(source_files), 'source file')} in the supported languages; "
                                         f"the benchmark's minimum is {minimum}")
    else:
        sample = f"{count(len(source_files), 'source file')}, {count(len(test_files), 'test file')}"
        result.set("static_test_file_share", len(match_tests(sources, tests)) / len(source_files), sample)
        if source_lines:
            result.set("test_code_line_ratio", test_lines / source_lines, sample)
        else:
            result.skip(["test_code_line_ratio"], "the source files are empty")

    stopped = ("needs a second Python process, which did not start (run the script from a file)"
               if not analysis.available else
               "the file analysis ran out of time" if seconds > limits["analysis_timeout_seconds"] else None)
    if stopped:
        result.skip((*DOCUMENTATION_METRICS, *COMPLEXITY_METRICS), stopped)
        return
    minimum = limits["doc_coverage_min_definitions"]
    if public < minimum:
        result.skip(["doc_comment_coverage"], f"{count(public, 'public definition')} in the languages with a rule; "
                                              f"the benchmark's minimum is {minimum}")
    else:
        result.set("doc_comment_coverage", documented / public, count(public, "public definition"))
    if slots < minimum:
        result.skip(["type_annotation_coverage"], f"{count(slots, 'Python parameter or return value')}; "
                                                  f"the benchmark's minimum is {minimum}")
    else:
        result.set("type_annotation_coverage", annotated / slots, f"{slots:,} Python parameters and return values")
    if unparsed:
        result.notes.append(f"{count(unparsed, 'Python file')} did not parse with Python "
                            f"{sys.version_info[0]}.{sys.version_info[1]} and left out of documentation and "
                            "annotation coverage; a newer Python may read more.")

    if not analysis.lizard:
        result.skip(COMPLEXITY_METRICS, "needs the optional Python package lizard, which is not installed for this "
                                        "Python")
    elif functions < limits["complexity_min_functions"]:
        result.skip(COMPLEXITY_METRICS, f"{count(functions, 'function')} found; the benchmark's minimum is "
                                        f"{limits['complexity_min_functions']}")
    else:
        sample = f"{count(functions, 'function')} in {count(complexity_read, 'file')}"
        result.set("mean_function_complexity", complexity / functions, sample)
        result.set("high_complexity_function_share", complex_functions / functions, sample)


def history_reaches(git, commit, since):
    """Whether the clone holds every commit from ``since`` on. A shallow clone does not when its history is cut
    at a commit inside the window, on any branch that was merged."""
    if not git.shallow:
        return True
    for line in git.records("log", "--format=%H %ct", commit):
        sha, when = line.decode("ascii").split()
        if sha in git.shallow and int(when) >= since.timestamp():
            return False
    return True


SHALLOW_REASON = "this is a shallow clone whose history does not cover the window; run git fetch --unshallow first"


def measure_concentration(git, commit, now, limits, result):
    metric = "top_author_commit_share_90d"
    since = now - timedelta(days=limits["concentration_window_days"])
    if not history_reaches(git, commit, since):
        result.skip([metric], SHALLOW_REASON)
        return
    commits = {}
    for line in git.records("-c", f"mailmap.blob={commit}:.mailmap", "log", "--use-mailmap", "--no-merges",
                            "--format=%aN%x09%aE", f"--since={since.isoformat()}", commit):
        name, _, email = line.decode("utf-8", "replace").rpartition("\t")
        name, email = name.strip().lower(), email.strip().lower()
        if name.endswith("[bot]") or email.split("@", 1)[0].endswith("[bot]"):
            continue
        author = email or name
        commits[author] = commits.get(author, 0) + 1
    total, minimum = sum(commits.values()), limits["concentration_min_commits"]
    if total < minimum:
        result.skip([metric], f"{count(total, 'commit')} by people in the last {limits['concentration_window_days']} "
                              f"days; the benchmark's minimum is {minimum}")
    else:
        result.set(metric, max(commits.values()) / total, count(total, "commit"))


def commit_changes(git, commit, since, until=None, renames_only=False):
    """(sha, commit time, [(added lines or None, old path, new path)]) per non-merge commit, oldest first."""
    args = ["log", "--no-merges", "--reverse", "-z", "-M", "--no-ext-diff", "--no-textconv", "--no-relative",
            "--format=%x01%H %ct", f"--since={since.isoformat()}"]
    if until:
        args.append(f"--until={until.isoformat()}")
    args += ["--name-status", "--diff-filter=R"] if renames_only else ["--numstat"]
    current, rename = None, None
    for token in git.records(*args, commit, sep=b"\0"):
        if rename is not None:  # a path, whatever it starts with
            rename.append(token.decode("utf-8", "surrogateescape"))
            if len(rename) == 3:
                current[2].append(tuple(rename))
                rename = None
            continue
        token = token.lstrip(b"\n")
        if token.startswith(b"\x01"):
            if current:
                yield current
            sha, when = token[1:].split()
            current, rename = (sha.decode("ascii"), int(when), []), None
        elif not token or current is None:
            continue
        elif renames_only:
            rename = [0] if token.startswith(b"R") else None
        else:
            added, _, path = token.split(b"\t", 2)
            added = None if added == b"-" else int(added)
            if path:
                path = path.decode("utf-8", "surrogateescape")
                current[2].append((added, path, path))
            else:  # a rename: the old and the new path follow
                rename = [added]
    if current:
        yield current


REWORK_METRICS = ("rework_rate_30d", "line_survival_rate_30d")


def measure_rework(git, commit, files, excluded, now, limits, blame_seconds, result):
    start = now - timedelta(days=limits["rework_window_start_days"])
    end = now - timedelta(days=limits["rework_window_end_days"])
    if not history_reaches(git, commit, start):
        result.skip(REWORK_METRICS, SHALLOW_REASON)
        return
    if git.own_attributes():
        result.skip(REWORK_METRICS, "this clone's own .git/info/attributes can change which lines a diff counts")
        return
    window, added_lines = set(), {}

    def follow_renames(changes):
        moved = [(new, added_lines.pop(old)) for _, old, new in changes if old != new and old in added_lines]
        for path, lines in moved:
            added_lines[path] = added_lines.get(path, 0) + lines

    for sha, when, changes in commit_changes(git, commit, start, end):
        if not start.timestamp() <= when < end.timestamp():
            continue
        window.add(sha)
        follow_renames(changes)
        for added, _, path in changes:
            if added and path not in excluded:
                added_lines[path] = added_lines.get(path, 0) + added
    if added_lines:
        for sha, _, changes in commit_changes(git, commit, end, renames_only=True):
            if sha not in window:
                follow_renames(changes)
    # Files over the blame size cap are taken to be data or generated output.
    added_lines = {p: n for p, n in added_lines.items()
                   if p not in files or (files[p][1] or 0) <= limits["blame_max_file_bytes"]}
    total = sum(added_lines.values())
    if total < limits["rework_min_added_lines"]:
        result.skip(REWORK_METRICS, f"{count(total, 'line')} added in the window ({start.date()} to {end.date()}); "
                                    f"the benchmark's minimum is {limits['rework_min_added_lines']}")
        return
    present = {p: n for p, n in added_lines.items() if p in files}
    present_total = sum(present.values())
    blamed = blamed_lines = survived = 0
    started = time.monotonic()
    for path in sorted(present, key=lambda p: (-present[p], p)):
        if blamed >= limits["blame_max_files"] or time.monotonic() - started > blame_seconds or git.out_of_time():
            break
        lines = 0
        try:
            for line in git.records("blame", "-w", "-M", "--no-textconv", "--porcelain", f"--since={start.isoformat()}",
                                    commit, "--", path, timeout=limits["blame_file_timeout_seconds"]):
                sha, space, _ = line.partition(b" ")
                lines += bool(space) and len(sha) == len(commit) and sha.decode("ascii", "replace") in window
        except GitError:
            continue
        blamed += 1
        blamed_lines += present[path]
        survived += min(lines, present[path])
    measured = (blamed_lines + total - present_total) / total
    if measured < limits["rework_min_sampled_share"]:
        result.skip(REWORK_METRICS, f"only {measured:.0%} of the added lines could be measured in time; the benchmark's "
                                    f"minimum is {limits['rework_min_sampled_share']:.0%} (see --blame-seconds)")
        return
    survival = survived * present_total / blamed_lines / total if blamed_lines else 0.0
    sample = (f"{count(total, 'added line')} ({start.date()} to {end.date()}), {count(blamed, 'file')} blamed, "
              f"{measured:.0%} measured")
    result.set("rework_rate_30d", 1 - survival, sample)
    result.set("line_survival_rate_30d", survival, sample)


# --- pull requests, through the user's own gh ------------------------------------------------------


PULL_REQUEST_QUERY = """
query($owner: String!, $name: String!, $first: Int!, $cursor: String) {
  rateLimit { remaining resetAt }
  repository(owner: $owner, name: $name) {
    stargazerCount
    primaryLanguage { name }
    pullRequests(first: $first, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        createdAt mergedAt state additions deletions
        author { login }
        reviews(first: 50) { nodes { submittedAt state author { login __typename } } }
      }
    }
  }
}
"""


def run_gh(programs, host, arguments, stdout=subprocess.PIPE):
    """gh, for ``host`` only. Tokens in the environment that gh would hand to any host are taken out, so a host
    other than github.com needs a sign-in stored with gh auth login for exactly that host."""
    without = ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_REPO", "GH_DEBUG"]
    if host != GITHUB:
        without += ["GH_TOKEN", "GITHUB_TOKEN"]
    env = programs.environment(without, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_TELEMETRY="0")
    try:
        return Children.run([programs.gh, *arguments, f"--hostname={host}"], GH_TIMEOUT_SECONDS, stdout, env=env,
                            cwd=os.path.abspath(os.sep))
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(arguments, 1, b"", str(error).encode())


def why_not_read(remote, args, programs):
    """Why the pull requests of this remote are out of the question, before asking gh; None when they are not."""
    if args.no_pull_requests:
        return "left out with --no-pull-requests"
    if not remote:
        return "the repository has no remote on a GitHub host"
    if remote[0] not in (GITHUB, args.github_host):
        return (f"the host of the repository's remote is {quoted(remote[0])}; if that is your GitHub Enterprise host, "
                "pass --github-host with its name")
    if not programs.gh:
        return "needs the optional GitHub CLI (gh), which is not installed"
    return None


def why_not_gh(remote, args, programs, signed_in):
    """Why pull requests of this remote are not read, or None. ``signed_in`` caches the answer per host. Nothing
    is contacted: gh only looks up its stored sign-in, and the token it prints is discarded unread."""
    reason = why_not_read(remote, args, programs)
    if reason:
        return reason
    host = remote[0]
    if host not in signed_in:
        signed_in[host] = run_gh(programs, host, ["auth", "token"], stdout=subprocess.DEVNULL).returncode == 0
    return None if signed_in[host] else f"gh is not signed in to {quoted(host)}"


class RateLimit:
    """What the repositories of one run learn about the GitHub rate limit: once it is low, all of them stop."""

    def __init__(self):
        self.reasons = {}

    def spent(self, host, reset_at=None):
        self.reasons.setdefault(host, "stopped to keep your GitHub rate limit"
                                + (f", which resets at {clean(reset_at)}" if reset_at else ""))
        return self.reasons[host]


def read_pull_requests(git, host, full_name, since, limit, rate_limit):
    """({"stars", "language"}, pull requests newest first, why the list is cut short or None)."""
    programs = git.programs
    owner, name = full_name.split("/")
    facts, pulls, cursor, sizes = {}, [], None, list(GH_PAGE_SIZES)
    while True:
        stop = rate_limit.reasons.get(host) or (OUT_OF_TIME if git.out_of_time() else None)
        if stop and pulls:
            return facts, pulls, stop
        if stop:
            raise CompareError(f"not read: {stop}")
        arguments = ["api", "graphql", "-f", f"query={PULL_REQUEST_QUERY}", "-f", f"owner={owner}",
                     "-f", f"name={name}", "-F", f"first={sizes[0]}"] + (["-f", f"cursor={cursor}"] if cursor else [])
        response = run_gh(programs, host, arguments)
        try:
            data = json.loads(response.stdout)["data"]
            repository = data["repository"]
            connection = repository["pullRequests"]
        except (ValueError, KeyError, TypeError):
            if b"rate limit" in (response.stdout + response.stderr).lower():
                rate_limit.spent(host)
                continue
            if len(sizes) > 1:  # a smaller page often passes where a large one times out
                sizes.pop(0)
                continue
            detail = response.stderr.decode("utf-8", "replace").strip().splitlines()
            reason = "gh could not read the pull requests" + (f": {quoted(detail[0])}" if detail else "")
            if pulls:
                return facts, pulls, reason
            raise CompareError(reason) from None
        facts = {"stars": repository["stargazerCount"], "language": (repository["primaryLanguage"] or {}).get("name")}
        for node in connection["nodes"]:
            if not node:
                continue
            if timestamp(node["createdAt"]) < since:
                return facts, pulls, None
            if len(pulls) >= limit:
                return facts, pulls, f"the limit of {limit:,} pull requests was reached (--max-pull-requests)"
            pulls.append(node)
        if not connection["pageInfo"]["hasNextPage"]:
            return facts, pulls, None
        if len(pulls) % 500 == 0:
            log(f"  {quoted(full_name)}: {len(pulls):,} pull requests read")
        cursor = connection["pageInfo"]["endCursor"]
        budget = data.get("rateLimit")
        if budget and budget["remaining"] < GH_MIN_REMAINING:
            return facts, pulls, rate_limit.spent(host, budget["resetAt"])


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def quantiles(values):
    """The benchmark's lower quantiles, with equal weights: the smallest value reaching the share."""
    ordered = sorted(values)
    return {name: ordered[max(0, math.ceil(q * len(ordered) - 1e-9) - 1)]
            for name, q in (("p25", 0.25), ("p50", 0.5), ("p75", 0.75))}


def measure_pull_requests(pulls, minimum, result, cut=None):
    dates = f", opened {pulls[-1]['createdAt'][:10]} to {pulls[0]['createdAt'][:10]}" if pulls else ""
    if cut:
        for metric in ("merge_rate", "cycle_time_hours"):
            result.unplaced[metric] = ("not placed: only the newest pull requests were read, and slow ones among them "
                                       "are still open")
    cycle, to_review, sizes = [], [], []
    merged = closed = reviewed = changes_requested = 0
    for pull in pulls:
        created, merged_at = timestamp(pull["createdAt"]), timestamp(pull["mergedAt"])
        merged += pull["state"] == "MERGED"
        closed += pull["state"] == "CLOSED"
        if pull["state"] == "MERGED" and merged_at and merged_at >= created:
            cycle.append((merged_at - created).total_seconds() / 3600)
        sizes.append((pull["additions"] or 0) + (pull["deletions"] or 0))
        author = ((pull["author"] or {}).get("login") or "").lower()
        reviews = []
        for review in (pull["reviews"] or {}).get("nodes") or []:
            reviewer = (review or {}).get("author") or {}
            login = (reviewer.get("login") or "").lower()
            if (not review or not review["submittedAt"] or reviewer.get("__typename") == "Bot"
                    or login.endswith("[bot]") or (author and login == author)):
                continue
            reviews.append(review)
        if reviews:
            reviewed += 1
            changes_requested += any(r["state"] == "CHANGES_REQUESTED" for r in reviews)
            first = min(timestamp(r["submittedAt"]) for r in reviews)
            if first >= created:
                to_review.append((first - created).total_seconds() / 3600)
    result.set("pr_count", len(pulls), count(len(pulls), "pull request") + dates)
    for metric, rows, noun, value in (
        ("merge_rate", merged + closed, "resolved pull request", lambda: merged / (merged + closed)),
        ("cycle_time_hours", len(cycle), "merged pull request", lambda: quantiles(cycle)),
        ("pr_size_lines", len(sizes), "pull request", lambda: quantiles(sizes)),
        ("time_to_first_review_hours", len(to_review), "reviewed pull request", lambda: quantiles(to_review)),
        ("changes_requested_rate", reviewed, "reviewed pull request", lambda: changes_requested / reviewed),
    ):
        if rows < minimum:
            result.skip([metric], f"{count(rows, noun)}; the benchmark's minimum is {minimum}")
        else:
            result.set(metric, value(), count(rows, noun) + dates)


# --- one repository -------------------------------------------------------------------------------


def largest_language(files, excluded):
    """The language with the most bytes, only to pick a comparison group."""
    totals = {}
    for path, (_, size) in files.items():
        language = LANGUAGE_GROUP_BY_EXTENSION.get(suffix(path))
        if language and size and path not in excluded:
            totals[language] = totals.get(language, 0) + size
    return max(sorted(totals), key=totals.get) if totals else None


def measure(git, label, remote, no_gh, args, benchmark, now, analysis, rate_limit):
    result, limits = Result(), benchmark.limits
    ref, commit, note = git.resolve(args.ref)
    result.notes += [note] if note else []
    committed = datetime.fromtimestamp(int(git.text("log", "-1", "--format=%ct", commit)), timezone.utc)
    files = list_files(git, commit)
    excluded = Exclusions(benchmark.inspection_method["excluded_paths"])
    blame_seconds = args.blame_seconds if args.blame_seconds is not None else limits["blame_budget_seconds"]
    for metrics, step in (
        (("agent_instructions_present", "ci_config_present", "readme_present", "contributing_present",
          "docs_directory_present"), lambda: measure_presence(files, benchmark.inspection_method, result)),
        (CONTENT_METRICS, lambda: measure_contents(git, files, excluded, limits, analysis, result)),
        (("top_author_commit_share_90d",), lambda: measure_concentration(git, commit, now, limits, result)),
        (REWORK_METRICS, lambda: measure_rework(git, commit, files, excluded, now, limits, blame_seconds, result)),
    ):
        try:
            step()
        except GitError as error:
            result.skip(metrics, str(error))
    result.skip(("code_lines", "comment_density"),
                "the benchmark counts lines with scc, whose language rules this script does not reproduce")

    facts = {}
    if no_gh:
        result.skip(PULL_REQUEST_METRICS, no_gh)
    else:
        try:
            facts, pulls, cut = read_pull_requests(git, *remote, args.since, args.max_pull_requests,
                                                   rate_limit)
            measure_pull_requests(pulls, benchmark.method["suppression"]["repository_summary_min_rows"], result, cut)
            result.notes.append("Pull requests are by all authors, bots included."
                                + (f" The list is not complete: {cut}." if cut else ""))
        except CompareError as error:
            result.skip(PULL_REQUEST_METRICS, str(error))
    for metric, reason in NOT_ATTEMPTED.items():
        result.skip([metric], reason)

    if (now - committed).days > 7:
        result.notes.append(f"The measured commit is {(now - committed).days} days old. If the remote has moved on, "
                            "fetch first: windows are counted back from today.")
    guessed = None if git.partial else largest_language(files, excluded)
    language = args.language or facts.get("language") or guessed
    source = "--language" if args.language else "GitHub" if facts.get("language") else "largest by file size"
    stars = args.stars if args.stars is not None else facts.get("stars")
    groups = [("cohort", benchmark.cohort, f"cohort {benchmark.cohort}")]
    if language:
        groups.append(("primary_language", language, f"language {quoted(language)} ({source})"))
    if stars is not None:
        band = next(name for limit, name in STAR_BANDS if stars < limit)
        groups.append(("star_band", band, f"stars {band}"))
    return {"repository": quoted(label), "ref": quoted(ref), "commit": commit,
            "commit_date": committed.date().isoformat(),
            "groups": [{"segment": s, "value": v, "label": text, "published": benchmark.cell(s, v) is not None}
                       for s, v, text in groups],
            "metrics": compare(result, groups, benchmark), "notes": result.notes}


def compare(result, groups, benchmark):
    """One entry per metric, in the benchmark's category order, with the benchmark figures beside it."""
    order = {c["id"]: i for i, c in enumerate(benchmark.metrics["categories"])}
    entries = []
    for metric in sorted({*result.values, *result.reasons} & set(benchmark.definitions),
                         key=lambda m: (order[benchmark.definitions[m]["category"]], m)):
        definition = benchmark.definitions[metric]
        entry = {"id": metric, "name": definition["canonical_name"], "category": definition["category"],
                 "unit": definition["unit"], "definition": definition["definition"]}
        if metric not in result.values:
            entries.append({**entry, "value": None, "not_computed": result.reasons[metric]})
            continue
        entry.update(value=rounded(result.values[metric], definition["precision"]), sample=result.samples[metric],
                     benchmark=[])
        if metric in PULL_REQUEST_METRICS:
            cells = [(groups[0][2], benchmark.pull_requests)]
        else:
            cells = [(text, benchmark.cell(segment, value)) for segment, value, text in groups]
        for text, cell in cells:
            figure = (cell or {}).get("metrics", {}).get(metric)
            if figure is not None and metric != "pr_count":
                placed = {"group": text, "is_cohort": text == groups[0][2], "figure": figure,
                          "sample": cell["metric_samples"][metric],
                          "position": position(entry["value"], figure)}
                if metric in result.unplaced:
                    placed.update(position=None, position_withheld=result.unplaced[metric])
                entry["benchmark"].append(placed)
        entries.append(entry)
    return entries


def rounded(value, precision):
    if isinstance(value, dict):
        return {k: rounded(v, precision) for k, v in value.items()}
    return value if isinstance(value, bool) else round(value, precision) if precision else int(round(value))


def position(value, figure):
    if isinstance(value, bool):
        return None  # a fact against the share of repositories where it holds
    if not isinstance(figure, dict):
        return ("above" if value > figure else "below" if value < figure else "equal to") + " the pooled rate"
    value = value["p50"] if isinstance(value, dict) else value
    return "below p25" if value < figure["p25"] else "above p75" if value > figure["p75"] else "within the middle half"


# --- discovery ------------------------------------------------------------------------------------

# Folders that hold dependencies, build output or caches. One that is a clone itself is still found.
DEPENDENCY_FOLDERS = frozenset("""
node_modules bower_components vendor third_party venv site-packages __pycache__ pods carthage deriveddata target build
dist lost+found $recycle.bin
""".split())
# Media and system folders, left out only directly below the home folder or the top of a disk.
SYSTEM_FOLDERS = frozenset("""
applications library system volumes pictures music movies public proc sys dev run snap windows programdata appdata
""".split()) | {"program files", "program files (x86)"}
BUNDLE_ENDINGS = (".app", ".photoslibrary", ".framework", ".xcodeproj", ".bundle")
NEW_REPOSITORY_DAYS = 30
OUTSIDE = "its .git points outside the searched folders"


def is_link(entry):
    """Whether a folder entry is a link of any kind, junctions and other Windows reparse points included."""
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return entry.is_symlink() or bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


class Discovery:
    """The clones below some folders. It lists folders and reads the small text files in .git that say where a
    clone keeps its history. It runs no program and follows no link."""

    def __init__(self, roots, max_depth, seconds):
        self.found, self.skipped, self.notes = [], [], []  # GitFiles; (path, reason); messages
        self.deadline = time.monotonic() + seconds
        self.max_depth = max_depth
        self.seen, self.by_name = set(), {}
        self.roots = [os.path.realpath(root) for root in roots]
        self.tops = {os.path.realpath(os.path.expanduser("~"))}
        paths = []
        for root in self.roots:
            if not os.path.isdir(root):
                raise CompareError(f"--discover: {quoted(root)} is not a folder")
            inside = enclosing_repository(root)
            if os.path.lexists(os.path.join(inside, ".git")):
                self.notes.append(f"{quoted(root)} is in a repository itself, so nothing below it was searched.")
                paths.append(inside)
            else:
                paths += self.search(root)
        self.paths = list(dict.fromkeys(paths))
        self.choose()
        if self.by_name:
            names = ", ".join(f"{quoted(name)} {number}" for name, number in sorted(self.by_name.items()))
            self.notes.append(f"{count(sum(self.by_name.values()), 'folder')} not searched, by name or as a Python "
                              f"environment: {names}. Hidden folders are not searched either.")

    def choose(self):
        """Leave out clones that lead elsewhere and further working trees; the most recently used come first."""
        clones = []
        folders = [*self.roots, *(os.path.join(path, ".git") for path in self.paths)]
        for path in self.paths:
            files = GitFiles(path)
            if files.leads_outside(folders):
                self.skipped.append((path, OUTSIDE))
            elif not files.usable():
                self.skipped.append((path, "its .git is empty or incomplete"))
            else:
                clones.append(files)
        clones.sort(key=lambda files: (files.dir != files.common_dir, files.path))  # main working trees first
        main = {}
        for files in clones:
            if files.common_dir in main:
                self.skipped.append((files.path, f"another working tree of {quoted(main[files.common_dir])}"))
            else:
                main[files.common_dir] = files.path
                self.found.append(files)
        self.found.sort(key=lambda files: (-files.last_used(), files.path))

    def search(self, root):
        """The clones below ``root``, level by level."""
        clones, device, level = [], os.lstat(root).st_dev, [root]
        for _ in range(self.max_depth + 1):
            below = []
            for folder in level:
                if time.monotonic() > self.deadline:
                    self.notes.append("The search ran out of time (--discover-seconds); there may be more clones.")
                    return clones
                if folder not in self.seen:
                    self.seen.add(folder)
                    below += self.look_into(folder, device, clones)
            level = below
        if level:
            self.notes.append(f"Folders more than {self.max_depth} levels down were not searched (--max-depth).")
        return clones

    def look_into(self, folder, device, clones):
        """Record ``folder`` if it is a clone; otherwise the folders to look into next."""
        try:
            with os.scandir(folder) as listing:
                entries = {entry.name: entry for entry in listing}
            if ".git" in entries:
                if is_link(entries[".git"]):
                    self.skipped.append((folder, "its .git is a link"))
                else:
                    clones.append(folder)
                return []
            if "HEAD" in entries and all(n in entries and entries[n].is_dir(follow_symlinks=False)
                                         for n in ("objects", "refs")):
                self.skipped.append((folder, "a bare repository"))
                return []
        except OSError:  # no permission, or gone meanwhile
            return []
        return [os.path.join(folder, name) for name, entry in sorted(entries.items())
                if self.worth_searching(folder, name, entry, device)]

    def worth_searching(self, folder, name, entry, device):
        path = os.path.join(folder, name)
        try:
            if name.startswith(".") or not entry.is_dir(follow_symlinks=False) or is_link(entry):
                return False
            # Not the entry's own st_dev, which is always 0 on Windows.
            if os.lstat(path).st_dev != device or name.lower().endswith(BUNDLE_ENDINGS):
                return False
        except OSError:
            return False
        top = folder in self.tops or os.path.dirname(folder) == folder
        by_name = (name.lower() in DEPENDENCY_FOLDERS or (top and name.lower() in SYSTEM_FOLDERS)
                   or os.path.isfile(os.path.join(path, "pyvenv.cfg")))
        if by_name and not os.path.lexists(os.path.join(path, ".git")):
            self.by_name[name] = self.by_name.get(name, 0) + 1
            return False
        return True


def filtered(files, args):
    """Why the --include, --exclude and --only-remote-host options leave out a clone, or None."""
    remote = files.remote()
    names = [n.lower() for n in (files.path, os.path.basename(files.path), remote[1] if remote else "") if n]

    def matches(patterns):
        return any(fnmatch.fnmatchcase(name, pattern.lower()) for name in names for pattern in patterns)

    if args.include and not matches(args.include):
        return "does not match --include"
    if args.exclude and matches(args.exclude):
        return "matches --exclude"
    if args.only_remote_host and (remote or [None])[0] != args.only_remote_host:
        return "its remote is on another host"
    return None


def discover(args):
    """The search, the clones to measure and [(folder, reason)] for the others. Runs no program."""
    search = Discovery(args.discover or ["."], args.max_depth, args.discover_seconds)
    left_out, kept = [(quoted(path), reason) for path, reason in search.skipped], []
    for files in search.found:
        reason = filtered(files, args)
        if not reason and len(kept) == args.max_repositories:
            reason = "over the limit of --max-repositories, and less recently used"
        if reason:
            left_out.append((quoted(files.path), reason))
        else:
            kept.append(files)
    return search, kept, left_out


def unsuitable(repository, search, args, now):
    """Why an opened clone is left out after all, or None. These checks need git, so the plan cannot make them."""
    git = repository.git
    # git's own answer, checked again: it must agree with what the files said.
    folders = [*search.roots, *(os.path.join(path, ".git") for path in search.paths)]
    if leads_outside(git.dir, git.common_dir, folders):
        return OUTSIDE
    commit = git.resolve(args.ref)[1]
    if args.min_commits > 1:
        commits = int(git.text("rev-list", "--count", f"--max-count={args.min_commits}", commit))
        if commits < args.min_commits:
            return f"{count(commits, 'commit')}, fewer than --min-commits"
    cutoff = now - timedelta(days=NEW_REPOSITORY_DAYS)
    if not git.shallow and not git.text("log", "-1", "--format=%H", f"--until={cutoff.isoformat()}", commit):
        return f"too new: its first commit is less than {NEW_REPOSITORY_DAYS} days old"
    return None


def open_discovered(kept, search, programs, args, now, pool):
    """(repositories to measure, [(folder, reason)] for the others)."""
    def look(files):
        repository = Repository(files.path, programs)
        try:
            return repository, repository.error or unsuitable(repository, search, args, now)
        except Exception as error:
            return repository, failure(error)

    looked = list(pool.map(look, kept))
    repositories = sorted((r for r, reason in looked if not reason), key=lambda r: (r.label.lower(), r.path))
    return repositories, [(quoted(r.path), reason) for r, reason in looked if reason]


def estimate(clones, pull_requests, args):
    """A rough time range in words, from the size of each clone and the most pull-request pages to read.
    ``pull_requests``: how many of the clones may have pull requests read."""
    low, high = 3.0 * pull_requests, 2.5 * math.ceil(args.max_pull_requests / GH_PAGE_SIZES[0]) * pull_requests
    for files in clones:
        try:
            with os.scandir(os.path.join(files.common_dir, "objects", "pack")) as listing:
                size = sum(entry.stat(follow_symlinks=False).st_size for entry in listing) / 1e6
        except OSError:
            size = 0
        low += 1.5 + size / 50
        high += 3 * (1.5 + size / 50)
    jobs = min(args.jobs, len(clones))
    low, high = low / jobs, high / jobs
    if high < 90:
        return f"about {max(5, round(low))} to {max(10, round(high))} seconds"
    return f"about {max(1, round(low / 60))} to {max(2, math.ceil(high / 60))} minutes"


# --- report ---------------------------------------------------------------------------------------


PRIVATE_NOTICE = "This report names your repositories. It stays on this machine unless you share it."
SHORT_NAMES = {
    "cycle_time_hours": "Cycle time", "merge_rate": "Merge rate", "pr_size_lines": "PR size",
    "time_to_first_review_hours": "First review", "changes_requested_rate": "Changes requested",
    "rework_rate_30d": "Rework 30 d", "line_survival_rate_30d": "Line survival 30 d",
    "mean_function_complexity": "Mean complexity", "high_complexity_function_share": "Complex functions",
    "doc_comment_coverage": "Doc coverage", "static_test_file_share": "Tested files",
    "test_code_line_ratio": "Test to code", "type_annotation_coverage": "Type hints",
    "top_author_commit_share_90d": "Top author",
    "agent_instructions_present": "Agent instructions", "ci_config_present": "CI",
    "contributing_present": "Contributing guide", "docs_directory_present": "Docs folder", "readme_present": "README",
}
# The state of one repository on one metric: its key, its sign (so colour is never alone) and its words.
STATES = {
    "below": ("\u25bc", "below p25"), "middle": ("\u25cf", "within the middle half"), "above": ("\u25b2", "above p75"),
    "withheld": ("\u25cb", "not placed"), "value": ("", "no quartiles to place it on"), "none": ("\u2013", "not computed"),
}


PLACED = ("below", "middle", "above")


def state_of(entry):
    if not entry or "not_computed" in entry:
        return "none"
    placed = against_cohort(entry) or {}
    if placed.get("position_withheld"):
        return "withheld"
    return next((key for key in ("below", "middle", "above") if placed.get("position") == STATES[key][1]), "value")


def against_cohort(entry):
    """The entry's comparison with the cohort, not with a language or star group; None when there is none."""
    return next((placed for placed in entry.get("benchmark", []) if placed["is_cohort"]), None)


def middle(value):
    return value["p50"] if isinstance(value, dict) else value


def shown(value, unit):
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return " / ".join(shown(value[q], unit) for q in ("p25", "p50", "p75"))
    if unit.startswith("share"):
        return f"{value * 100:.1f}%"
    return f"{value:,}" + (" h" if unit == "hours" else "")


def shown_benchmark(entry, figure):
    """A benchmark figure; for a presence fact it is the share of repositories where the fact holds."""
    text = shown(figure, entry["unit"])
    return f"{text} of repositories" if isinstance(entry["value"], bool) else text


def shown_position(placed):
    return placed["position"] or placed.get("position_withheld", "")


def shown_sample(sample):
    parts = [f"{sample['rows']:,} pull requests"] if "rows" in sample else []
    return " in ".join([*parts, f"{sample['repositories']:,} repositories"])


def method_notes(benchmark, lizard_version, since):
    published = benchmark.inspection_method
    notes = [
        "Windows, minimum samples, excluded paths and the lists of CI, documentation and agent instruction files are "
        "read from the benchmark's published method file.",
        "The benchmark does not publish these rules, so this script restates them: which file names count as tests and "
        "how a test is matched to a source file, which lines count as public declarations and documentation comments, "
        "how excluded-path patterns are matched, how files are sampled in very large repositories, how renamed files "
        "are followed for rework, that AGENTS.md, CLAUDE.md and GEMINI.md count in any folder, and that the listed "
        "practice files are found without regard to case.",
        "Rework and line survival use the history in your clone. The benchmark's own clones hold 91 days, and it leaves "
        "out commits at the edge of that history, so a branch started long ago can count here and not there.",
        "The code metrics describe the commit named above, not uncommitted work. Windows are counted back from the "
        "time of this run, so one large commit entering or leaving a window can move rework between two runs.",
    ]
    mine = {lang.name for lang in LANGUAGE_BY_EXTENSION.values()}
    documented = {lang.name for lang in LANGUAGE_BY_EXTENSION.values() if lang.docs}
    if (mine != set(published.get("test_mapping_languages", mine))
            or documented != set(published.get("doc_comment_languages", documented))):
        notes.append("The benchmark's list of supported languages has changed since this script was written. Update the "
                     "script before relying on the test and documentation figures.")
    if lizard_version:
        notes.append(f"Function complexity is measured with the installed lizard {lizard_version}; "
                     "the benchmark does not publish its lizard version, and versions can count differently.")
    if since is not None:
        floor = benchmark.method["date_floor"]
        notes.append("Pull-request figures cover all authors together, because the markers the benchmark uses to tell "
                     "people, agents and bots apart are not published. Reviews by bots and by the author are left out, "
                     "as the benchmark does. Every pull request read counts once; the benchmark samples and weights.")
        if since.date().isoformat() != floor:
            notes.append(f"Pull requests are read from {since.date()}; the benchmark's figures start on {floor}.")
    return notes


LIMITS = [
    "One repository is set against a distribution over many. A position says how it differs, not whether it is good or "
    "bad: the benchmark's definitions name no better direction for any metric.",
    "For code metrics the benchmark's quartiles are over repositories. For pull-request metrics they are over pooled "
    "pull requests, so a repository's median falls in the middle half more easily.",
    "Language and star groups span every cohort.",
    "Small samples move a lot. Read the sample beside each figure.",
    "The benchmark describes sampled public GitHub repositories. Private teams may work differently, so treat its "
    "figures as reference points, not targets.",
]


class Portfolio:
    """The measured repositories of a report, looked at by metric."""

    def __init__(self, report):
        self.repositories = [r for r in report["repositories"] if "error" not in r]
        self.cells = [{m["id"]: m for m in r["metrics"]} for r in self.repositories]
        self.metrics = {}
        for cells in self.cells:
            for metric, entry in cells.items():
                if metric not in self.metrics or "not_computed" in self.metrics[metric]:
                    self.metrics[metric] = entry  # one with a value, where a repository has one
        order = {c["id"]: i for i, c in enumerate(report["benchmark"]["categories"])}
        ranked = sorted(self.metrics.values(), key=lambda m: (order[m["category"]], m["id"]))
        done = [m for m in ranked if "not_computed" not in m]
        self.facts = [m for m in done if isinstance(m["value"], bool)]
        self.figures = [m for m in done if not isinstance(m["value"], bool) and m["id"] != "pr_count"]
        self.missing = [m for m in ranked if "not_computed" in m]

    def entries(self, metric):
        """(repository name, entry) for the repositories with a value, highest first."""
        pairs = [(r["repository"], cells[metric]) for r, cells in zip(self.repositories, self.cells)
                 if metric in cells and "not_computed" not in cells[metric]]
        return sorted(pairs, key=lambda pair: (-middle(pair[1]["value"]), pair[0]))

    def positions(self, metric):
        """How many repositories are in each state."""
        states = [state_of(cells.get(metric)) for cells in self.cells]
        return {state: states.count(state) for state in STATES}

    def standing_out(self):
        """Up to five plain sentences on the metrics where most placed repositories fall on one side."""
        lines = []
        for m in self.figures:
            tally = self.positions(m["id"])
            placed = sum(tally[state] for state in PLACED)
            for state in ("below", "above"):
                if placed >= 3 and tally[state] * 2 > placed:
                    lines.append((-tally[state] / placed, -placed, m["id"],
                                  f"{m['name']}: {tally[state]} of {placed} placed repositories are {STATES[state][1]}."))
        return [line[-1] for line in sorted(lines)[:5]]


def build_blocks(report, charts):
    """The report as (kind, content) blocks: h1 to h5, p, list, table, and for HTML heat, chart, section, tiles,
    notice and contact. ``charts`` is False for Markdown, which shows the tables behind the charts."""
    benchmark, repositories = report["benchmark"], report["repositories"]
    portfolio = Portfolio(report)
    many = len(repositories) > 1
    yield "h1", "Repository comparison with the open SDLC benchmark"
    yield "notice", PRIVATE_NOTICE
    yield "tiles", [
        ("Repositories measured", f"{len(portfolio.repositories)}" + (f" of {len(repositories)}" if many else "")),
        ("Benchmark edition", benchmark["edition"]), ("Benchmark cohort", benchmark["cohort"]),
        ("Report date", report["generated_at"][:10])]
    if many and portfolio.repositories:
        yield from overview_blocks(portfolio, benchmark, charts)
    elif charts and portfolio.repositories:
        yield "h2", "Metric by metric"
        yield from metric_blocks(portfolio, benchmark)
    if many:
        yield "h2", "Repository by repository"
    for repository in repositories:
        blocks = list(repository_blocks(repository, benchmark, 4 if many else 3, definitions=not many))
        if many:
            yield "section", (repository["repository"], blocks)
        else:
            yield "h2", repository["repository"]
            yield from blocks
    if report["left_out"]:
        yield "h2", "Found but not measured"
        yield "table", (["Folder", "Reason"], report["left_out"])
    if report["discovery_notes"]:
        yield "list", report["discovery_notes"]
    if many and portfolio.metrics:
        yield "h2", "What each metric means"
        yield "list", [f"{m['name']}: {m['definition']}" for m in [*portfolio.figures, *portfolio.facts]]
    yield "h2", "Method notes"
    yield "list", report["method_notes"]
    yield "h2", "Limits"
    yield "list", report["limits"]
    yield "h2", "Cite the benchmark"
    yield "p", report["citation"]
    yield "p", (f"Files read: {', '.join(benchmark['files'])}. The figures derive in part from public datasets with "
                f"their own licences, listed in {API}/{BENCHMARK_FILES['method']}.")
    yield "contact", None


def overview_blocks(portfolio, benchmark, charts):
    yield "h2", "Overview"
    yield "p", (f"Where each repository falls against the benchmark's quartiles for cohort {benchmark['cohort']}. The "
                "colours and signs show a side, not a judgement: no metric in the benchmark names a better direction.")
    notable = portfolio.standing_out()
    if notable:
        yield "h3", "Where most repositories are on one side"
        yield "list", notable
    yield "h3", "Repositories and metrics"
    yield "heat", portfolio
    if portfolio.missing:
        yield "p", ("Not computed for any repository: " + ", ".join(m["name"] for m in portfolio.missing)
                    + ". The reasons are in each repository's section.")
    placed = [m for m in portfolio.figures if isinstance((against_cohort(m) or {}).get("figure"), dict)]
    if placed:
        yield "h3", "How the positions spread"
        rows = [[m["name"], *(str(n) for n in tally_columns(portfolio.positions(m["id"])))] for m in placed]
        yield "chart", (lambda number: spread_chart(portfolio, placed, number),
                        (["Metric", "Below p25", "Middle half", "Above p75", "Not placed or not computed"], rows), True)
    yield "h2", "Metric by metric"
    yield from metric_blocks(portfolio, benchmark)


def tally_columns(tally):
    placed = [tally[state] for state in PLACED]
    return (*placed, sum(tally.values()) - sum(placed))


def metric_blocks(portfolio, benchmark):
    """A chart for every metric with a benchmark figure, then one for the practice files, by category."""
    for category in benchmark["categories"]:
        figures = [m for m in portfolio.figures if m["category"] == category["id"]]
        metrics = [m for m in figures if against_cohort(m)]
        facts = [m for m in portfolio.facts if m["category"] == category["id"]]
        if not figures and not facts:
            continue
        yield "h3", category["label"]
        if len(metrics) < len(figures):
            yield "p", (f"No chart, because the benchmark has no figure for cohort {benchmark['cohort']}: "
                        + ", ".join(m["name"] for m in figures if m not in metrics)
                        + ". Comparisons with language and star groups are in each repository's section.")
        for m in metrics:
            pairs = portfolio.entries(m["id"])
            cohort = against_cohort(m)
            rows = [[name, shown(entry["value"], m["unit"]), shown_position(against_cohort(entry)), entry["sample"]]
                    for name, entry in pairs]
            rows.append(["Benchmark", shown(cohort["figure"], m["unit"]), "", shown_sample(cohort["sample"])])
            yield "chart", (lambda number, m=m, pairs=pairs, figure=cohort["figure"]:
                            metric_chart(m, pairs, figure, number),
                            (["Repository", m["name"], "Position", "Sample"], rows), len(pairs) <= 25)
        if facts:
            total = len(portfolio.repositories)
            rows = [[m["name"], f"{sum(e['value'] for _, e in portfolio.entries(m['id']))} of {total}",
                     shown(against_cohort(m)["figure"], m["unit"]) if against_cohort(m) else "n/a"] for m in facts]
            yield "chart", (lambda number, facts=facts: facts_chart(portfolio, facts, number),
                            (["Practice file", "Your repositories", "Benchmark repositories"], rows), True)


def repository_blocks(repository, benchmark, level, definitions):
    heading = f"h{level}"
    if "error" in repository:
        yield "p", f"Not measured: {repository['error']}"
        return
    yield "p", f"Measured at {repository['ref']}, commit {repository['commit'][:12]} of {repository['commit_date']}."
    unpublished = [g["label"] for g in repository["groups"] if not g["published"]]
    if unpublished:
        yield "p", f"The benchmark publishes no code figures for: {', '.join(unpublished)}."
    done = [m for m in repository["metrics"] if "not_computed" not in m]
    yield heading, "Summary"
    rows = []
    for m in done:
        first = against_cohort(m)
        rows.append([m["name"], shown(m["value"], m["unit"]),
                     shown_benchmark(m, first["figure"]) if first else "no comparable figure",
                     shown_position(first) if first else ""])
    yield "table", (["Metric", "This repository", f"Benchmark, cohort {benchmark['cohort']}", "Position"], rows)
    yield "p", ("Three numbers are the 25th percentile, the median and the 75th percentile. Where this repository "
                "has three, its median is placed.")
    for category in benchmark["categories"]:
        metrics = [m for m in done if m["category"] == category["id"]]
        if not metrics:
            continue
        yield heading, category["label"]
        rows = []
        for m in metrics:
            mine = [m["name"], shown(m["value"], m["unit"]), m["sample"]]
            for b in m["benchmark"]:
                rows.append([*mine, b["group"], shown_benchmark(m, b["figure"]), shown_sample(b["sample"]),
                             shown_position(b)])
                mine = ["", "", ""]
            if not m["benchmark"]:
                rows.append([*mine, "", "no comparable figure", "", ""])
        yield "table", (["Metric", "This repository", "Sample", "Benchmark group", "Benchmark", "Benchmark sample",
                         "Position"], rows)
        if definitions:
            yield "list", [f"{m['name']}: {m['definition']}" for m in metrics]
    yield heading, "Not computed"
    yield "table", (["Metric", "Reason"],
                    [[m["name"], m["not_computed"]] for m in repository["metrics"] if "not_computed" in m])
    if repository["notes"]:
        yield heading, "Notes on this repository"
        yield "list", repository["notes"]


# --- charts: inline SVG, readable without scripts --------------------------------------------------

CHART_WIDTH, LABEL_WIDTH, VALUE_WIDTH, ROW = 1040, 260, 96, 26
PLOT_LEFT, PLOT_RIGHT = LABEL_WIDTH + 12, CHART_WIDTH - VALUE_WIDTH


def xml(text):
    return html.escape(clean(unquoted(text)))


def fitted(text, cells):
    """``text`` shortened in the middle to about ``cells`` character widths."""
    text = clean(unquoted(text))

    def width(part):
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in part)

    if width(text) <= cells:
        return text
    head = tail = ""
    for i in range(len(text)):
        if width(head + text[i] + text[len(text) - 1 - i] + tail) > cells - 1:
            break
        head, tail = head + text[i], text[len(text) - 1 - i] + tail
    return f"{head}\u2026{tail}"


def number_text(value):
    return f"{value:.1f}".rstrip("0").rstrip(".")


def svg(number, width, height, title, description, body):
    """One accessible drawing. ``number`` makes its ids unique in the page."""
    return (f'<svg viewBox="0 0 {width} {height}" role="img" aria-labelledby="t{number} d{number}">'
            f'<title id="t{number}">{xml(title)}</title><desc id="d{number}">{xml(description)}</desc>'
            + "".join(body) + "</svg>")


def text_at(x, y, text, anchor="start", css="", hover=None):
    hover = f"<title>{xml(hover)}</title>" if hover else ""
    return (f'<text x="{number_text(x)}" y="{number_text(y)}" text-anchor="{anchor}"'
            + (f' class="{css}"' if css else "") + f">{hover}{xml(text)}</text>")


def mark(x, y, state, hover):
    """A circle or a triangle with a ring in the surface colour; the shape repeats what the colour says."""
    x, y = round(x, 1), round(y, 1)
    if state in ("below", "above"):
        side = 1 if state == "below" else -1
        points = f"{number_text(x - 6)},{number_text(y - 5 * side)} {number_text(x + 6)}," \
                 f"{number_text(y - 5 * side)} {number_text(x)},{number_text(y + 6 * side)}"
        shape = f'<polygon points="{points}" class="mark {state}"/>'
    else:
        shape = f'<circle cx="{number_text(x)}" cy="{number_text(y)}" r="5" class="mark {state}"/>'
    # A larger clear circle makes the hover text easy to reach.
    hit = f'<circle cx="{number_text(x)}" cy="{number_text(y)}" r="12" class="hit"/>'
    return f"<g><title>{xml(hover)}</title>{hit}{shape}</g>"


class Scale:
    """Values to positions: linear from zero, or logarithmic for hours and lines, which spread over decades."""

    def __init__(self, values, unit):
        self.unit = unit
        self.log = unit in ("hours", "lines")
        top = max([v for v in values if v is not None] + [0])
        if self.log:
            positive_values = [v for v in values if v] or [1]
            self.low = math.floor(math.log10(max(min(positive_values), 0.01)))
            self.high = max(math.ceil(math.log10(max(top, 0.01))), self.low + 1)
            self.ticks = [10 ** e for e in range(self.low, self.high + 1)]
        else:
            top = top or 1
            step = 10 ** math.floor(math.log10(top))
            step = next(step * f for f in (0.1, 0.2, 0.25, 0.5, 1, 2, 5) if top / (step * f) <= 6)
            self.high = step * math.ceil(top / step - 1e-9)
            if unit.startswith("share"):
                self.high = min(self.high, 1.0)
            self.ticks = [step * i for i in range(int(round(self.high / step)) + 1)]

    def __call__(self, value):
        if self.log:
            share = (math.log10(value) - self.low) / (self.high - self.low) if value > 0 else 0
        else:
            share = value / self.high
        return PLOT_LEFT + (PLOT_RIGHT - PLOT_LEFT) * min(max(share, 0), 1)

    def below(self, value):
        """Whether ``value`` is too small for the logarithmic scale and is drawn at its edge."""
        return self.log and value < 10 ** self.low

    def tick_text(self, value):
        if self.unit.startswith("share"):
            return f"{number_text(value * 100)}%"
        return (f"{value:,.0f}" if value >= 1 and self.log else f"{value:g}") + (" h" if self.unit == "hours" else "")


def axis(scale, top, bottom):
    for tick in scale.ticks:
        x = scale(tick)
        yield f'<line x1="{number_text(x)}" x2="{number_text(x)}" y1="{top}" y2="{bottom}" class="grid"/>'
        yield text_at(x, bottom + 18, scale.tick_text(tick), "middle", "tick")


def metric_chart(m, pairs, figure, number):
    """Every repository as a mark on the benchmark's p25 to p75 band, highest first."""
    unit, quartiles = m["unit"], isinstance(figure, dict)
    values = [v for _, e in pairs for v in (e["value"].values() if isinstance(e["value"], dict) else [e["value"]])]
    scale = Scale([*values, *(figure.values() if quartiles else [figure])], unit)
    top, bottom = 34, 34 + ROW * len(pairs)
    line = scale(middle(figure))
    body = []
    if quartiles:
        left, right = scale(figure["p25"]), scale(figure["p75"])
        body.append(f'<rect x="{number_text(left)}" y="{top}" width="{number_text(max(right - left, 1))}" '
                    f'height="{bottom - top}" class="band"/>')
    body += axis(scale, top, bottom)
    body.append(f'<line x1="{number_text(line)}" x2="{number_text(line)}" y1="{top - 8}" y2="{bottom}" class="median"/>')
    name = "median" if quartiles else "pooled rate"
    off_scale = False
    anchor = "end" if line > (PLOT_LEFT + PLOT_RIGHT) / 2 else "start"
    offset = -6 if anchor == "end" else 6
    body.append(text_at(line + offset, top - 12, f"Benchmark {name} {shown(middle(figure), unit)}", anchor, "note"))
    for i, (repository, entry) in enumerate(pairs):
        y = top + ROW * i + ROW / 2
        value, placed = entry["value"], against_cohort(entry)
        hover = f"{unquoted(repository)}: {shown(value, unit)}, {shown_position(placed)} ({entry['sample']})"
        body.append(text_at(LABEL_WIDTH, y + 4, fitted(repository, 34), "end", "name", hover=repository))
        if isinstance(value, dict):
            body.append(f'<line x1="{number_text(scale(value["p25"]))}" x2="{number_text(scale(value["p75"]))}" '
                        f'y1="{number_text(y)}" y2="{number_text(y)}" class="spread"/>')
        if scale.below(middle(value)):
            off_scale = True
            body.append(text_at(PLOT_LEFT - 9, y + 4.5, "\u2039", "end", "edge", hover="below the scale"))
        body.append(mark(scale(middle(value)), y, state_of(entry), hover))
        body.append(text_at(CHART_WIDTH, y + 4, shown(middle(value), unit), "end", "value"))
    tally = [state_of(e) for _, e in pairs]
    description = (f"{len(pairs)} repositories. " + ", ".join(
        f"{tally.count(s)} {STATES[s][1]}" for s in PLACED) + "." if quartiles else
        f"{len(pairs)} repositories against one pooled rate of {shown(figure, unit)}.")
    subtitle = (f"Shaded: benchmark p25 to p75, {shown(figure['p25'], unit)} to {shown(figure['p75'], unit)}."
                if quartiles else "The benchmark publishes one pooled rate for this metric, so no quartile band.")
    if any(isinstance(e["value"], dict) for _, e in pairs):
        subtitle += " Mark: the repository's median. Thin line: its own p25 to p75."
    if scale.log:
        subtitle += " Logarithmic scale."
    if off_scale:
        subtitle += f" \u2039 at the left edge: below {scale.tick_text(scale.ticks[0])}, too small for the scale."
    return m["name"], subtitle, svg(number, CHART_WIDTH, bottom + 26, m["name"], description, body), \
        [*(PLACED if quartiles else ()), *(["withheld"] if "withheld" in tally else [])]


def spread_chart(portfolio, metrics, number):
    """For each metric, how many repositories are on each side."""
    total = len(portfolio.repositories)
    top, body = 8, []
    unit = (PLOT_RIGHT - PLOT_LEFT) / total
    for i, m in enumerate(metrics):
        y, x = top + ROW * i, PLOT_LEFT
        body.append(text_at(LABEL_WIDTH, y + 17, fitted(m["name"], 34), "end", "name"))
        for state, amount in zip(("below", "middle", "above", "rest"), tally_columns(portfolio.positions(m["id"]))):
            if not amount:
                continue
            width = unit * amount
            words = STATES[state][1] if state in STATES else "not placed or not computed"
            body.append(f'<g><title>{xml(m["name"])}: {amount} of {total} {words}</title>'
                        f'<rect x="{number_text(x)}" y="{y + 4}" width="{number_text(max(width - 2, 1))}" height="18" '
                        f'rx="3" class="fill {state}"/>'
                        + (text_at(x + 8, y + 17.5, str(amount), "start", f"on {state}") if width >= 24 else "") + "</g>")
            x += width
    names = f"{len(metrics)} metrics, {total} repositories; the counts are in the table below the chart."
    return "Repositories by position", "Each bar is all your measured repositories.", \
        svg(number, CHART_WIDTH, top + ROW * len(metrics) + 8, "Repositories by position", names, body), \
        ["below", "middle", "above", "rest"]


def facts_chart(portfolio, facts, number):
    """The share of the user's repositories with each practice file, beside the benchmark's share."""
    total = len(portfolio.repositories)
    scale = Scale([1], "share")
    top, bottom = 12, 12 + ROW * len(facts)
    body = list(axis(scale, top, bottom))
    for i, m in enumerate(facts):
        y = top + ROW * i + ROW / 2
        having = sum(e["value"] for _, e in portfolio.entries(m["id"]))
        body.append(text_at(LABEL_WIDTH, y + 4, m["name"], "end", "name"))
        if against_cohort(m):
            figure = against_cohort(m)["figure"]
            x, share = scale(figure), shown(figure, m["unit"])
            body.append(f'<g><title>{xml(m["name"])}: {share} of benchmark repositories</title><line '
                        f'x1="{number_text(x)}" x2="{number_text(x)}" y1="{number_text(y - 9)}" '
                        f'y2="{number_text(y + 9)}" class="reference"/></g>')
        body.append(mark(scale(having / total), y, "value", f"{m['name']}: {having} of {total} of your repositories"))
        body.append(text_at(CHART_WIDTH, y + 4, f"{having} of {total}", "end", "value"))
    return "Practice files present", "Dot: the share of your repositories. Upright line: the benchmark's share.", \
        svg(number, CHART_WIDTH, bottom + 26, "Practice files present",
            f"{len(facts)} kinds of file, as a share of {total} repositories and of the benchmark's.", body), []


def to_markdown(blocks):
    def plain(text):
        return re.sub(r"([\\`*|<>\[\]]|(?<!\w)_|_(?!\w))", r"\\\1", text)

    def code_span(text):
        fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
        return f"{fence} {text} {fence}" if "`" in text or not text else f"`{text}`"

    def escape(text, cell=False):
        # In a table cell a pipe needs its backslash even inside a code span.
        return render(text, plain, lambda t: code_span(t).replace("|", "\\|") if cell else code_span(t))

    out = []
    for kind, content in blocks:
        if kind == "table":
            header, rows = content
            lines = [header, ["---"] * len(header)] + [[escape(c, cell=True) for c in row] for row in rows]
            out.append("\n".join("| " + " | ".join(line) + " |" for line in lines))
        elif kind == "list":
            out.append("\n".join(f"- {escape(item)}" for item in content))
        elif kind == "tiles":
            out.append("\n".join(f"- {escape(label)}: {escape(value)}" for label, value in content))
        elif kind == "heat":
            header, rows = heat_rows(content)
            out.append(to_markdown([("table", (header, [[row[0], *(words for _, words in row[1:])] for row in rows])),
                                    ("p", HEAT_KEY)]).rstrip("\n"))
        elif kind == "chart":
            out.append(to_markdown([("table", content[1])]).rstrip("\n"))
        elif kind == "section":
            out.append(to_markdown([("h3", content[0]), *content[1]]).rstrip("\n"))
        elif kind == "contact":
            out.append(f"---\n\n## {CONTACT_TITLE}\n\n{CONTACT_TEXT}\n\n[Contact Sparkey]({CONTACT_PAGE}) or write to "
                       f"[{CONTACT_EMAIL}](mailto:{CONTACT_EMAIL}).")
        elif kind == "notice":
            out.append(f"> {escape(content)}")
        else:
            out.append((f"{'#' * int(kind[1])} " if kind != "p" else "") + escape(content))
    return "\n\n".join(out) + "\n"


HEAT_NOTE = "\u25cb not placed, \u2013 not computed. A value without a sign has no quartiles to place it on."
HEAT_KEY = f"\u25bc below p25, \u25cf within the middle half, \u25b2 above p75, {HEAT_NOTE}"


def heat_rows(portfolio):
    """Header and rows of the overview: each cell is its state and its text."""
    rows = []
    for repository, cells in zip(portfolio.repositories, portfolio.cells):
        row = [repository["repository"]]
        for m in portfolio.figures:
            entry = cells.get(m["id"])
            state = state_of(entry)
            value = "" if state == "none" else shown(middle(entry["value"]), m["unit"])
            row.append((state, f"{STATES[state][0]} {value}".strip()))
        rows.append(row)
    return ["Repository", *(SHORT_NAMES.get(m["id"], m["name"]) for m in portfolio.figures)], rows


STYLE = """
:root{color-scheme:light dark;--page:#f7f8f9;--surface:#fff;--ink:#191919;--ink2:#5c6166;--line:#e3e5e8;--axis:#c2c5c9;
--band:#e9ebee;--below:#2370cd;--middle:#8b9097;--above:#f47230;--rest:#e6e8eb;--on-below:#fff;--on-middle:#0b0b0b;
--on-above:#0b0b0b;--on-rest:#5c6166;--tint-below:#d6e8fd;--tint-middle:#eceef0;--tint-above:#fde3d5;--accent:#191919;
--on-accent:#fff}
@media(prefers-color-scheme:dark){:root{--page:#0e0f10;--surface:#191919;--ink:#efefef;--ink2:#a3a7ab;--line:#303336;
--axis:#474b4f;--band:#2a2d30;--below:#338ced;--middle:#8b9097;--above:#e76624;--rest:#33373b;--on-below:#0b0b0b;
--on-middle:#0b0b0b;--on-above:#0b0b0b;--on-rest:#a3a7ab;--tint-below:#173a63;--tint-middle:#303336;--tint-above:#5c2f16;
--accent:#efefef;--on-accent:#191919}}
*{box-sizing:border-box}
body{font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);background:var(--page);margin:0}
main{max-width:1240px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:28px;line-height:1.25;margin:0 0 16px;letter-spacing:-.01em}
h2{font-size:21px;margin:48px 0 12px}h3{font-size:16px;margin:28px 0 10px}h4,h5{font-size:14px;margin:22px 0 8px}
p{max-width:80ch;margin:0 0 12px}li{max-width:90ch;margin:4px 0}p,li{overflow-wrap:anywhere}ul{padding-left:20px}
code{font:.92em ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;overflow-wrap:anywhere}
.notice{border-left:3px solid var(--axis);padding:6px 14px;color:var(--ink2);margin:0 0 24px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:0 0 8px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.tile span{display:block;color:var(--ink2);font-size:13px}.tile b{font-size:22px;font-weight:600}
.scroll{overflow-x:auto;margin:12px 0}
table{border-collapse:collapse;width:100%;font-size:13.5px;background:var(--surface)}
th,td{border:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top}
th{font-weight:600;color:var(--ink2)}
.heat th,.heat td{text-align:right;padding:7px 6px;font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.heat thead th{white-space:normal;vertical-align:bottom;line-height:1.25}
.heat th:first-child{text-align:left;position:sticky;left:0;background:var(--surface);color:var(--ink);min-width:210px;
max-width:300px;overflow-wrap:break-word;white-space:normal}.heat code{overflow-wrap:break-word;font-size:12px}
.heat .below{background:var(--tint-below)}.heat .middle{background:var(--tint-middle)}
.heat .above{background:var(--tint-above)}.heat .none{color:var(--ink2)}
.key{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;color:var(--ink2);margin:8px 0}
.key span{display:inline-flex;align-items:center;gap:6px}.key svg{width:14px;height:14px}
figure{background:var(--surface);border:1px solid var(--line);border-radius:8px;margin:0 0 16px;padding:18px 20px 12px;
break-inside:avoid}
figcaption b{font-size:15px;font-weight:600;display:block}figcaption{color:var(--ink2);font-size:13px;margin-bottom:10px}
figcaption b{color:var(--ink)}
figure .plot{overflow-x:auto}figure .plot>svg{display:block;width:100%;min-width:720px;height:auto}
svg text{font-size:12.5px;fill:var(--ink2)}svg .name,svg .value{fill:var(--ink)}svg .value,svg .tick{
font-variant-numeric:tabular-nums}
.grid{stroke:var(--line);stroke-width:1}.band{fill:var(--band)}
.median,.reference{stroke:var(--ink2);stroke-width:1.5}.median{stroke-dasharray:6 4}.reference{stroke-width:2.5}
.spread{stroke:var(--axis);stroke-width:2;stroke-linecap:round}.hit{fill:transparent}
.mark{stroke:var(--surface);stroke-width:2;paint-order:stroke}.mark.value,.mark.none{fill:var(--ink)}
.mark.withheld{fill:var(--surface);stroke:var(--ink);stroke-width:1.75}svg .edge{fill:var(--ink);font-weight:600}
.mark.below,.fill.below{fill:var(--below)}.mark.middle,.fill.middle{fill:var(--middle)}
.mark.above,.fill.above{fill:var(--above)}.fill.rest{fill:var(--rest)}
svg .on{font-weight:600}svg .on.below{fill:var(--on-below)}svg .on.middle{fill:var(--on-middle)}
svg .on.above{fill:var(--on-above)}svg .on.rest{fill:var(--on-rest)}
details{margin:8px 0}summary{cursor:pointer}figure summary{font-size:13px;color:var(--ink2)}
details.repository{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:12px 18px}
details.repository>summary{font-weight:600}
.contact{margin-top:64px;border-top:1px solid var(--axis);padding-top:36px}
.contact h2{margin-top:0}.contact a{display:inline-block;margin:8px 12px 0 0;padding:10px 18px;border-radius:8px;
border:1px solid var(--accent);color:var(--ink);text-decoration:none;font-weight:600}
.contact a.main{background:var(--accent);color:var(--on-accent)}
a:focus-visible,summary:focus-visible{outline:2px solid var(--below);outline-offset:2px}
@media print{:root{--page:#fff}main{max-width:none;padding:0}*{print-color-adjust:exact;-webkit-print-color-adjust:exact}
@page{size:landscape;margin:12mm}details::details-content{content-visibility:visible;block-size:auto}.data{display:none}
.scroll,.plot{overflow:visible}figure .plot>svg{min-width:0}h2,h3,h4,h5{break-after:avoid}
.heat th,.heat td{font-size:10px;padding:5px 4px}.heat th:first-child{min-width:150px}}
"""


def key_html(states):
    """The legend: the shape, its colour and its words."""
    parts = []
    for state in states:
        if state == "rest":
            shape = '<rect x="1" y="1" width="12" height="12" rx="3" class="fill rest"/>'
            words = "not placed or not computed"
        else:
            shape, words = mark(7, 7, state, STATES[state][1]), STATES[state][1]
        parts.append(f'<span><svg viewBox="0 0 14 14" aria-hidden="true">{shape}</svg>{words}</span>')
    return f'<div class="key">{"".join(parts)}</div>' if parts else ""


def to_html(blocks):
    """One self-contained page: inline styles and drawings, no script and nothing to load. The content security
    policy in it makes a browser refuse any request, should something ever slip in."""
    numbers = iter(range(1, 1_000_000))

    def escape(text):
        return render(text, html.escape, lambda t: f"<code>{html.escape(t)}</code>")

    def table(header, rows):
        return ('<div class="scroll"><table><thead><tr>' + "".join(f'<th scope="col">{escape(c)}</th>' for c in header)
                + "</tr></thead><tbody>"
                + "".join("<tr>" + "".join(f"<td>{escape(c)}</td>" for c in row) + "</tr>" for row in rows)
                + "</tbody></table></div>")

    def heat(portfolio):
        header, rows = heat_rows(portfolio)
        return (key_html(["below", "middle", "above"])
                + '<div class="scroll"><table class="heat"><thead><tr>'
                + "".join(f'<th scope="col">{escape(c)}</th>' for c in header) + "</tr></thead><tbody>"
                + "".join(f'<tr><th scope="row">{escape(row[0])}</th>' + "".join(
                    f'<td class="{state}" title="{STATES[state][1]}">{escape(words)}</td>' for state, words in row[1:])
                    + "</tr>" for row in rows)
                + f"</tbody></table></div><p>{escape(HEAT_NOTE)}</p>")

    def chart(draw, content, is_open):
        title, subtitle, drawing, states = draw(next(numbers))
        figure = (f'<div class="plot">{drawing}</div>{key_html(states)}<details class="data"><summary>Table</summary>'
                  f"{table(*content)}</details>")
        caption = f"<figcaption><b>{escape(title)}</b>{escape(subtitle)}</figcaption>"
        if not is_open:
            figure = f"<details><summary>Show the chart ({len(content[1]) - 1} repositories)</summary>{figure}</details>"
        return f"<figure>{caption}{figure}</figure>"

    def convert(content_blocks):
        for kind, content in content_blocks:
            if kind == "table":
                yield table(*content)
            elif kind == "list":
                yield "<ul>" + "".join(f"<li>{escape(item)}</li>" for item in content) + "</ul>"
            elif kind == "tiles":
                yield '<div class="tiles">' + "".join(
                    f'<div class="tile"><span>{escape(label)}</span><b>{escape(value)}</b></div>'
                    for label, value in content) + "</div>"
            elif kind == "heat":
                yield heat(content)
            elif kind == "chart":
                yield chart(*content)
            elif kind == "section":
                yield (f'<details class="repository"><summary>{escape(content[0])}</summary>'
                       + "\n".join(convert(content[1])) + "</details>")
            elif kind == "notice":
                yield f'<p class="notice">{escape(content)}</p>'
            elif kind == "contact":
                yield (f'<section class="contact"><h2>{CONTACT_TITLE}</h2><p>{CONTACT_TEXT}</p>'
                       f'<a class="main" href="{CONTACT_PAGE}" rel="noreferrer">Contact Sparkey</a>'
                       f'<a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a></section>')
            else:
                yield f"<{kind}>{escape(content)}</{kind}>"

    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer">'
            f"<title>Repository comparison with the open SDLC benchmark</title><style>{STYLE}</style></head><body><main>\n"
            + "\n".join(convert(blocks)) + "\n</main></body></html>\n")


# --- command line ---------------------------------------------------------------------------------


def date_argument(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a date such as 2025-01-01") from None


def positive(text):
    if not text.isdigit() or int(text) == 0:
        raise argparse.ArgumentTypeError("expected a whole number above 0")
    return int(text)


def parse_arguments(argv):
    parser = argparse.ArgumentParser(
        description="Compare local git repositories with the open SDLC benchmark. Nothing about them is sent anywhere.")
    parser.add_argument("paths", nargs="*", metavar="PATH", help="local repositories (default: the current directory)")
    parser.add_argument("--cohort", default="all", help="benchmark cohort to compare with (default: all)")
    parser.add_argument("--since", type=date_argument, default="2025-01-01", metavar="DATE",
                        help="read pull requests opened from this day on (default: 2025-01-01, the benchmark's start)")
    parser.add_argument("--plan", action="store_true",
                        help="only say what would be measured and which hosts would be contacted; contacts nothing")
    parser.add_argument("--out", metavar="FILE", help="write the report to this file, best kept outside the "
                                                      "repositories; never through a link (default: print it)")
    parser.add_argument("--format", choices=("md", "html", "json"),
                        help="report format (default: by the ending of --out, else html with charts for several "
                             "repositories and md for one)")
    parser.add_argument("--no-pull-requests", action="store_true", help="do not use gh; code metrics only")
    parser.add_argument("--github-host", type=str.lower, metavar="HOST",
                        help="also let gh read pull requests from this GitHub Enterprise host, when it is the host of "
                             "the repository's remote (default: github.com only)")
    parser.add_argument("--max-pull-requests", type=positive, default=1000, metavar="N",
                        help="most pull requests to read per repository, newest first (default: 1000)")
    parser.add_argument("--blame-seconds", type=positive, metavar="N",
                        help="time limit for git blame per repository (default: the benchmark's own)")
    parser.add_argument("--ref", help="branch, tag or commit to measure (default: the remote's default branch as last "
                                      "fetched, else HEAD)")
    parser.add_argument("--language", metavar="NAME", help="GitHub language name of the benchmark group to compare with")
    parser.add_argument("--stars", type=int, metavar="N", help="star count, to pick the benchmark's star group")
    parser.add_argument("--offline-benchmark", metavar="DIR",
                        help="read the benchmark files from this copy of the API's v1 folder; no request is made")
    parser.add_argument("--repository-seconds", type=positive, default=900, metavar="N",
                        help="time budget of each repository; what is not measured by then is listed (default: 900)")
    parser.add_argument("--jobs", type=positive, default=min(4, os.cpu_count() or 1), metavar="N",
                        help="repositories measured at the same time (default: 4, or the number of processors if lower)")
    found = parser.add_argument_group("finding repositories")
    found.add_argument("--discover", nargs="*", metavar="ROOT",
                       help="find the git clones below these folders (default: the current one) and measure them all")
    found.add_argument("--max-depth", type=positive, default=4, metavar="N",
                       help="folder levels to search below each ROOT (default: 4)")
    found.add_argument("--max-repositories", type=positive, default=50, metavar="N",
                       help="most repositories to measure, the most recently used first (default: 50)")
    found.add_argument("--discover-seconds", type=positive, default=60, metavar="N",
                       help="time limit of the search (default: 60)")
    found.add_argument("--include", action="append", metavar="GLOB",
                       help="only repositories whose folder path, folder name or owner/name matches; repeatable")
    found.add_argument("--exclude", action="append", metavar="GLOB", help="leave out those that match; repeatable")
    found.add_argument("--only-remote-host", type=str.lower, metavar="HOST",
                       help="only repositories whose remote is on this host")
    found.add_argument("--min-commits", type=positive, default=1, metavar="N",
                       help="only repositories with at least this many commits")
    args = parser.parse_args(argv)
    if args.discover is not None and args.paths:
        parser.error("give either PATHs or --discover")
    return args


def report_format(args, number):
    ending = os.path.splitext(args.out or "")[1].lower().lstrip(".")
    guess = {"md": "md", "html": "html", "htm": "html", "json": "json"}.get(ending)
    return args.format or guess or ("html" if number > 1 or args.discover is not None else "md")


def network_lines(args, github):
    """Which hosts a run contacts, and for what. ``github`` is the sentence about the GitHub CLI."""
    lines = []
    if args.offline_benchmark:
        lines.append("Network: this script makes no request (--offline-benchmark).")
    else:
        proxy = ", through the HTTPS proxy your environment sets" if urllib.request.getproxies().get("https") else ""
        lines.append(f"Network: this script contacts {BENCHMARK_HOST} only, to download public benchmark files{proxy}.")
    lines.append(f"GitHub CLI: {github}")
    lines.append("Nothing about your repositories is sent to the benchmark.")
    return lines


class Repository:
    """One folder: opened, or with the reason it could not be."""

    def __init__(self, path, programs):
        self.path = os.path.abspath(path)
        self.label = os.path.basename(self.path) or "repository"
        self.git = self.remote = self.error = self.no_gh = None
        try:
            git = Git(path, programs)
            self.remote = git.remote()
            self.label = self.remote[1] if self.remote else self.label
            self.git = git
        except Exception as error:  # reported for this repository; the others are still measured
            self.error = failure(error)


def tell_apart(repositories):
    """Clones of one remote get their folder added to the name."""
    labels = [r.label for r in repositories]
    for repository in repositories:
        if labels.count(repository.label) > 1:
            repository.label += f" ({os.path.basename(repository.path)})"
    labels = [r.label for r in repositories]
    for i, repository in enumerate(repositories):
        if labels.count(labels[i]) > 1:
            repository.label += f" #{labels[:i + 1].count(labels[i])}"


def failure(error):
    if isinstance(error, (CompareError, GitError)):
        return str(error)
    where = traceback.extract_tb(error.__traceback__)[-1]
    return f"unexpected {type(error).__name__} in {where.name}, line {where.lineno}: {quoted(error)}"


def check_target(path, folders):
    """Refuse a report path that is, or leads through, something an inspected repository could have planted."""
    target = os.path.abspath(path)
    try:
        if not stat.S_ISREG(os.lstat(target).st_mode):
            raise CompareError("--out names a link, a folder or a special file; give a new or a regular file")
    except FileNotFoundError:
        pass
    parent = os.path.dirname(target)
    step = parent
    while os.path.dirname(step) != step:
        if os.path.islink(step) and (is_inside(os.path.realpath(os.path.dirname(step)), folders)
                                     or is_inside(os.path.realpath(step), folders)):
            raise CompareError("--out goes through a link into or out of an inspected repository")
        step = os.path.dirname(step)
    if not os.path.isdir(parent):
        raise CompareError("the folder of --out does not exist")
    return target


def write_report(path, folders, text):
    """Write to a new file beside the target, then put it in place, which replaces a link instead of following it."""
    target = check_target(path, folders)
    temporary = f"{target}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    Children.unfinished = temporary
    try:
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(temporary, target)
    except OSError as error:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise CompareError(f"could not write the report: {error}") from None
    finally:
        Children.unfinished = None


def main(argv=None, now=None):
    args = parse_arguments(argv)
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        try:
            return run(args, now, pool)
        except CompareError as error:
            log(f"error: {error}")
            return 2
        finally:
            pool.shutdown(wait=True, cancel_futures=True)


def run(args, now, pool):
    if args.plan:
        return show_plan(args)
    left_out, discovery_notes, kept, search = [], [], [], None
    if args.discover is not None:
        search, kept, left_out = discover(args)
        # A report must not go through a link that any of the searched folders could have planted.
        folders = [*search.roots, *search.paths, *(path for path, _ in search.skipped)]
        discovery_notes = search.notes
    else:
        folders = [enclosing_repository(p) for p in args.paths or ["."]]
    if args.out:
        check_target(args.out, folders)
    programs = Programs(search.paths if search else folders)
    if not programs.git:
        raise CompareError("git was not found (programs inside the repositories or the current folder are not used)")
    if search:
        repositories, more = open_discovered(kept, search, programs, args, now, pool)
        left_out = sorted(left_out + more)
    else:
        repositories = [Repository(p, programs) for p in args.paths or ["."]]
    if not repositories:
        raise CompareError("no repository to measure was found" + "".join(
            f"\n  left out: {name}: {reason}" for name, reason in left_out[:20]))
    signed_in = {}
    for repository in repositories:
        if repository.git:
            repository.no_gh = why_not_gh(repository.remote, args, programs, signed_in)
    tell_apart(repositories)
    hosts = sorted({r.remote[0] for r in repositories if r.git and not r.no_gh})
    for line in network_lines(args, f"your own gh reads pull requests from {', '.join(hosts)} (--no-pull-requests to "
                                    "skip)." if hosts else "not used."):
        log(line)
    benchmark = Benchmark(args.cohort, args.offline_benchmark)
    rate_limit, versions = RateLimit(), []

    def measure_one(repository):
        started = time.monotonic()
        analysis = None
        if repository.git:
            git = repository.git
            git.timeout = benchmark.limits["git_timeout_seconds"]
            git.deadline = started + args.repository_seconds
            try:
                analysis = Analysis(programs, [r.path for r in repositories])
                versions.append(analysis.lizard)
                measured = measure(git, repository.label, repository.remote, repository.no_gh, args, benchmark, now,
                                   analysis, rate_limit)
                log(f"{quoted(repository.label)}: measured in {time.monotonic() - started:.1f} s")
                return measured
            except Exception as error:  # reported for this repository; the others are still measured
                repository.error = failure(error)
            finally:
                if analysis:
                    analysis.close()
        log(f"{quoted(repository.label)}: not measured: {repository.error}")
        return {"repository": quoted(repository.label), "error": repository.error}

    log(f"Measuring {len(repositories)} " + ("repository" if len(repositories) == 1 else "repositories"))
    measured = list(pool.map(measure_one, repositories))
    report = {
        "tool": "compare_repository.py", "tool_version": VERSION, "generated_at": now.isoformat(),
        "benchmark": {"edition": benchmark.manifest["edition"], "cohort": benchmark.cohort,
                      "categories": benchmark.metrics["categories"],
                      "files": [f"{API}/{path}" for path in
                                (*BENCHMARK_FILES.values(), COHORT_FILE.format(benchmark.cohort))]},
        "repositories": measured, "left_out": [list(item) for item in left_out], "discovery_notes": discovery_notes,
        "method_notes": method_notes(benchmark, next(filter(None, versions), None),
                                     None if args.no_pull_requests else args.since),
        "limits": LIMITS,
        "citation": f"Sparkey AI, SDLC Benchmark: Open SDLC and AI Coding Agent Benchmark. {PAGE}. Licence: CC BY 4.0.",
    }
    text = write_text(report, report_format(args, len(repositories)))
    if args.out:
        write_report(args.out, folders, text)
        log(f"Report written to {quoted(args.out)}")
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.flush()
    if len(repositories) > 1:
        portfolio = Portfolio(report)
        for line in [f"Measured {len(portfolio.repositories)} of {len(repositories)} repositories.",
                     *portfolio.standing_out()]:
            log(line)
    log(f"{CONTACT_TITLE} {CONTACT_PAGE} or {CONTACT_EMAIL}")
    return 1 if any(r.error for r in repositories) else 0


def show_plan(args):
    """What a run would do, from file names, sizes, dates and small text files. No program runs, not even git."""
    lines, left_out, notes, problems = [], [], [], 0
    if args.discover is not None:
        search, clones, left_out = discover(args)
        notes = [*search.notes, f"The run itself also leaves out clones with no commit, with a first commit less than "
                                f"{NEW_REPOSITORY_DAYS} days old, or under --min-commits; telling needs git."]
        lines.append(f"Found {count(len(clones), 'clone')} to measure.")
    else:
        clones = []
        for path in args.paths or ["."]:
            files = GitFiles(enclosing_repository(path))
            if files.usable():
                clones.append(files)
            else:
                problems += 1
                lines.append(f"{quoted(os.path.abspath(path))}: cannot be measured: no repository found there.")
    programs = Programs([files.path for files in clones])
    hosts = {}
    for files in clones:
        remote = files.remote()
        pulls = why_not_read(remote, args, programs)
        if not pulls:
            hosts[remote[0]] = hosts.get(remote[0], 0) + 1
        used = files.last_used()
        when = f", last used {datetime.fromtimestamp(used, timezone.utc).date()}" if used else ""
        lines.append(f"{quoted(remote[1] if remote else os.path.basename(files.path))} in {quoted(files.path)}{when}: "
                     "code metrics; " + (f"no pull requests: {pulls}." if pulls else
                                         f"pull requests from {remote[0]} if gh is signed in there."))
    lines += [f"Left out: {name}: {reason}." for name, reason in left_out] + notes
    lines += network_lines(args, f"pull requests would be read from {', '.join(sorted(hosts))} by your own gh, if it is "
                                 "signed in there (--no-pull-requests to skip)." if hosts else "not used.")
    if clones:
        lines.append(f"Estimated time: {estimate(clones, sum(hosts.values()), args)}, a rough guess from the size of the "
                     "clones" + (" and the most pull requests that may be read." if hosts else "."))
    lines.append(f"Report: {report_format(args, len(clones))}, "
                 + (f"written to {quoted(args.out)}." if args.out else "printed."))
    lines.append("This was only the plan. It read folder names, file sizes and dates, and the small text files in .git "
                 "that name each clone's history folder and remote. It ran no program, contacted nothing and measured "
                 "nothing.")
    for line in lines:
        print(for_terminal(line))
    return 1 if problems else 0


def write_text(report, chosen):
    """The report in the chosen format."""
    if chosen == "json":
        return json.dumps(unquoted(report), indent=2) + "\n"
    blocks = build_blocks(report, charts=chosen == "html")
    return to_html(blocks) if chosen == "html" else to_markdown(blocks)


if __name__ == "__main__":
    if sys.argv[1:2] == [WORKER_OPTION]:
        analysis_worker()
    else:
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), Children.stop_all)
        sys.exit(main())
