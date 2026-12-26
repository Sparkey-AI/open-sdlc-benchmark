#!/usr/bin/env python3
"""Compare local git repositories with the open SDLC benchmark. Everything is measured on this machine.

    python3 -E compare_repository.py --plan                  # say what would be measured and contacted
    python3 -E compare_repository.py                         # the current repository, report on stdout
    python3 -E compare_repository.py PATH PATH --out ~/benchmark-report.md
    python3 -E compare_repository.py --format html --out ~/benchmark-report.html --no-pull-requests

Needs Python 3.9+ and git. The GitHub CLI (gh) is optional, for the pull-request metrics; lizard is
optional, for function complexity. -E makes Python ignore PYTHONPATH and similar variables, which could
otherwise load modules from an inspected repository before this script starts. (-I would also hide a lizard
installed with pip --user.)

What leaves the machine: nothing about your repositories, from this script. Its only requests are GETs
for the public files listed in BENCHMARK_FILES on BENCHMARK_HOST, with a fixed User-Agent and no query
string, through the HTTPS proxy if the environment sets one; --offline-benchmark DIR reads them from disk
and makes none. Pull-request metrics are read by your own gh from the host of the repository's remote,
github.com unless you pass --github-host; --no-pull-requests leaves gh out.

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
import ast
import fnmatch
import hashlib
import html
import json
import math
import pathlib
import re
import secrets
import stat
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.request
import warnings
from datetime import datetime, timedelta, timezone

VERSION = "0.2.0"  # the same as in the plugin manifests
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


def unquoted(value):
    """``value`` with the marks taken out, for JSON and the terminal."""
    if isinstance(value, dict):
        return {k: unquoted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unquoted(v) for v in value]
    return value.replace(QUOTE_OPEN, "").replace(QUOTE_CLOSE, "") if isinstance(value, str) else value


def log(message):
    print(clean(unquoted(message)), file=sys.stderr, flush=True)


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


class Programs:
    """git and gh, each looked up once, never in the current folder or an inspected repository."""

    def __init__(self, folders):
        """``folders``: real paths of the repositories."""
        folders = [*folders, os.path.realpath(os.getcwd())]
        self.path = [e for e in os.environ.get("PATH", os.defpath).split(os.pathsep)
                     if os.path.isabs(e) and not is_inside(os.path.realpath(e), folders)]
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
            found = subprocess.run([programs.git, *_GIT_OPTIONS, "rev-parse", "--absolute-git-dir"], cwd=path,
                                   env=programs.environment(["GIT_"], **GIT_ENVIRONMENT),
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CompareError(f"cannot open the folder with git: {quoted(error)}") from None
        if found.returncode:
            raise CompareError("not a git repository, or git refuses to read it: "
                               + quoted(found.stderr.decode("utf-8", "replace")))
        self.dir = os.fsdecode(found.stdout.rstrip(b"\r\n"))
        self.timeout = timeout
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
        return subprocess.Popen([self.programs.git, *self.options, *args], cwd=self.dir, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kwargs)

    def records(self, *args, sep=b"\n", timeout=None, ok=(0,)):
        """git's output split on ``sep``, as it is produced, under a time limit."""
        timeout = timeout or self.timeout
        process = self.popen(args, stdin=subprocess.DEVNULL)
        timed_out = threading.Event()
        timer = threading.Timer(timeout, lambda: (timed_out.set(), process.kill()))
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
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        if timed_out.is_set():
            raise GitError(f"git {args[0]} took longer than {timeout:.0f} s")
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
                timer = threading.Timer(self.timeout, process.kill)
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
            process.kill()
            process.stdout.close()
            try:
                process.stdin.close()
            except OSError:
                pass
            process.wait()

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
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, **self.options)
        ready = self.exchange(None)
        self.available = ready is not None
        self.lizard = ready["lizard"] if ready else None

    def exchange(self, request):
        """The worker's answer, or None when it ran out of time or ended."""
        timer = threading.Timer(FILE_ANALYSIS_SECONDS, self.process.kill)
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
            self.process.kill()
            self.process.wait()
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
            continue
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
               if not analysis.available else "the file analysis ran out of time" if seconds > limits["analysis_timeout_seconds"] else None)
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
        if blamed >= limits["blame_max_files"] or time.monotonic() - started > blame_seconds:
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
        return subprocess.run([programs.gh, *arguments, f"--hostname={host}"], env=env, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=subprocess.PIPE, timeout=GH_TIMEOUT_SECONDS,
                              cwd=os.path.abspath(os.sep))
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(arguments, 1, b"", str(error).encode())


def why_not_gh(remote, args, programs, signed_in):
    """Why pull requests of this remote are not read, or None. ``signed_in`` caches the answer per host. Nothing
    is contacted: gh only looks up its stored sign-in, and the token it prints is discarded unread."""
    if args.no_pull_requests:
        return "left out with --no-pull-requests"
    if not remote:
        return "the repository has no remote on a GitHub host"
    host = remote[0]
    if host not in (GITHUB, args.github_host):
        return (f"the host of the repository's remote is {quoted(host)}; if that is your GitHub Enterprise host, pass "
                "--github-host with its name")
    if not programs.gh:
        return "needs the optional GitHub CLI (gh), which is not installed"
    if host not in signed_in:
        signed_in[host] = run_gh(programs, host, ["auth", "token"], stdout=subprocess.DEVNULL).returncode == 0
    return None if signed_in[host] else f"gh is not signed in to {quoted(host)}"


def read_pull_requests(programs, host, full_name, since, limit):
    """({"stars", "language"}, pull requests newest first, why the list is cut short or None)."""
    owner, name = full_name.split("/")
    facts, pulls, cursor, sizes = {}, [], None, list(GH_PAGE_SIZES)
    while True:
        arguments = ["api", "graphql", "-f", f"query={PULL_REQUEST_QUERY}", "-f", f"owner={owner}",
                     "-f", f"name={name}", "-F", f"first={sizes[0]}"] + (["-f", f"cursor={cursor}"] if cursor else [])
        response = run_gh(programs, host, arguments)
        try:
            data = json.loads(response.stdout)["data"]
            repository = data["repository"]
            connection = repository["pullRequests"]
        except (ValueError, KeyError, TypeError):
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
        cursor = connection["pageInfo"]["endCursor"]
        budget = data.get("rateLimit")
        if budget and budget["remaining"] < GH_MIN_REMAINING:
            return facts, pulls, f"stopped to keep your GitHub rate limit, which resets at {budget['resetAt']}"
        log(f"  {len(pulls):,} pull requests read")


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


def measure(git, label, remote, no_gh, args, benchmark, now, analysis):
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
            facts, pulls, cut = read_pull_requests(git.programs, *remote, args.since, args.max_pull_requests)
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
                placed = {"group": text, "figure": figure, "sample": cell["metric_samples"][metric],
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


# --- report ---------------------------------------------------------------------------------------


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


def build_blocks(report):
    """The report as (kind, content) blocks: h1, h2, h3, p, list and table."""
    benchmark = report["benchmark"]
    yield "h1", "Repository comparison with the open SDLC benchmark"
    yield "p", (f"Benchmark edition {benchmark['edition']}, cohort {benchmark['cohort']}. Report made on "
                f"{report['generated_at'][:10]} with compare_repository.py {VERSION}.")
    for repository in report["repositories"]:
        yield "h2", repository["repository"]
        if "error" in repository:
            yield "p", f"Not measured: {repository['error']}"
            continue
        yield "p", f"Measured at {repository['ref']}, commit {repository['commit'][:12]} of {repository['commit_date']}."
        unpublished = [g["label"] for g in repository["groups"] if not g["published"]]
        if unpublished:
            yield "p", f"The benchmark publishes no code figures for: {', '.join(unpublished)}."
        done = [m for m in repository["metrics"] if "not_computed" not in m]
        yield "h3", "Summary"
        rows = []
        for m in done:
            first = m["benchmark"][0] if m["benchmark"] else None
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
            yield "h3", category["label"]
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
            yield "list", [f"{m['name']}: {m['definition']}" for m in metrics]
        yield "h3", "Not computed"
        yield "table", (["Metric", "Reason"],
                        [[m["name"], m["not_computed"]] for m in repository["metrics"] if "not_computed" in m])
        if repository["notes"]:
            yield "h3", "Notes on this repository"
            yield "list", repository["notes"]
    yield "h2", "Method notes"
    yield "list", report["method_notes"]
    yield "h2", "Limits"
    yield "list", report["limits"]
    yield "h2", "Cite the benchmark"
    yield "p", report["citation"]
    yield "p", (f"Files read: {', '.join(benchmark['files'])}. The figures derive in part from public datasets with "
                f"their own licences, listed in {API}/{BENCHMARK_FILES['method']}.")


def render(text, plain, literal):
    """``text`` with its quoted parts passed through ``literal`` and the rest through ``plain``."""
    parts = re.split(f"{QUOTE_OPEN}(.*?){QUOTE_CLOSE}", str(text))
    return "".join(literal(clean(p)) if i % 2 else plain(clean(p)) for i, p in enumerate(parts))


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
        else:
            out.append({"h1": "# ", "h2": "## ", "h3": "### ", "p": ""}[kind] + escape(content))
    return "\n\n".join(out) + "\n"


STYLE = """body{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1c2024;
background:#fff}table{border-collapse:collapse;width:100%;margin:1rem 0;font-size:14px}th,td{border:1px solid #d5d9de;
padding:.4rem .6rem;text-align:left;vertical-align:top}th{background:#f3f5f7}h2{margin-top:2.5rem;border-bottom:1px solid
#d5d9de}div{overflow-x:auto}@media(prefers-color-scheme:dark){body{background:#16181b;color:#e4e7ea}th{background:#22262a}
th,td,h2{border-color:#3a4047}}"""


def to_html(blocks):
    def escape(text):
        return render(text, html.escape, lambda t: f"<code>{html.escape(t)}</code>")

    out = []
    for kind, content in blocks:
        if kind == "table":
            header, rows = content
            out.append("<div><table><thead><tr>" + "".join(f"<th>{escape(c)}</th>" for c in header) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{escape(c)}</td>" for c in row) + "</tr>" for row in rows)
                       + "</tbody></table></div>")
        elif kind == "list":
            out.append("<ul>" + "".join(f"<li>{escape(item)}</li>" for item in content) + "</ul>")
        else:
            out.append(f"<{kind}>{escape(content)}</{kind}>")
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>Repository comparison with the open SDLC benchmark</title><style>{STYLE}</style></head><body>\n"
            + "\n".join(out) + "\n</body></html>\n")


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
    parser.add_argument("--format", choices=("md", "html", "json"), default="md", help="report format (default: md)")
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
    return parser.parse_args(argv)


def network_lines(repositories, args):
    """Which hosts a run contacts, and for what."""
    lines = []
    if args.offline_benchmark:
        lines.append("Network: this script makes no request (--offline-benchmark).")
    else:
        proxy = ", through the HTTPS proxy your environment sets" if urllib.request.getproxies().get("https") else ""
        lines.append(f"Network: this script contacts {BENCHMARK_HOST} only, to download public benchmark files{proxy}.")
    hosts = sorted({r.remote[0] for r in repositories if r.git and not r.no_gh})
    lines.append(f"GitHub CLI: your own gh reads pull requests from {', '.join(hosts)} (--no-pull-requests to skip)."
                 if hosts else "GitHub CLI: not used.")
    lines.append("Nothing about your repositories is sent to the benchmark.")
    return lines


class Repository:
    """One PATH: opened, or with the reason it could not be."""

    def __init__(self, path, args, programs, signed_in):
        self.label = os.path.basename(os.path.abspath(path)) or "repository"
        self.git = self.remote = self.error = self.no_gh = None
        try:
            git = Git(path, programs)
            self.remote = git.remote()
            self.label = self.remote[1] if self.remote else self.label
            self.no_gh = why_not_gh(self.remote, args, programs, signed_in)
            self.git = git
        except Exception as error:  # reported for this repository; the others are still measured
            self.error = failure(error)

    def plan(self, args):
        if self.git:
            try:
                ref, commit, _ = self.git.resolve(args.ref)
            except Exception as error:
                self.error = failure(error)
        if self.error:
            return f"{quoted(self.label)}: cannot be measured: {self.error}"
        pulls = f"no pull requests: {self.no_gh}" if self.no_gh else f"pull requests from {self.remote[0]} through gh"
        return f"{quoted(self.label)}: code metrics at {quoted(ref)}, commit {commit[:12]}; {pulls}"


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


def main(argv=None, now=None):
    args = parse_arguments(argv)
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    paths = args.paths or ["."]
    folders = [enclosing_repository(p) for p in paths]
    programs = Programs(folders)
    if not programs.git:
        log("error: git was not found (programs inside the repositories or the current folder are not used)")
        return 2
    signed_in = {}
    repositories = [Repository(p, args, programs, signed_in) for p in paths]
    if args.plan:
        for line in [*(r.plan(args) for r in repositories), *network_lines(repositories, args),
                     "Report: " + (f"written to {args.out}" if args.out else "printed")
                     + ". This was only the plan: nothing was contacted or measured."]:
            print(clean(unquoted(line)))
        return 1 if any(r.error for r in repositories) else 0
    analysis = None
    try:
        if args.out:
            check_target(args.out, folders)
        for line in network_lines(repositories, args):
            log(line)
        benchmark = Benchmark(args.cohort, args.offline_benchmark)
        analysis = Analysis(programs, folders)
        measured = []
        for repository in repositories:
            if repository.git:
                log(f"Measuring {quoted(repository.label)}")
                started = time.monotonic()
                repository.git.timeout = benchmark.limits["git_timeout_seconds"]
                try:
                    measured.append(measure(repository.git, repository.label, repository.remote, repository.no_gh,
                                            args, benchmark, now, analysis))
                    log(f"  done in {time.monotonic() - started:.1f} s")
                    continue
                except Exception as error:  # reported for this repository; the others are still measured
                    repository.error = failure(error)
            log(f"  {quoted(repository.label)}: not measured: {repository.error}")
            measured.append({"repository": quoted(repository.label), "error": repository.error})
        text = write_text(args, benchmark, measured, now, analysis)
        if args.out:
            write_report(args.out, folders, text)
            log(f"Report written to {args.out}")
        else:
            sys.stdout.buffer.write(text.encode("utf-8"))
            sys.stdout.flush()
    except CompareError as error:
        log(f"error: {error}")
        return 2
    finally:
        if analysis:
            analysis.close()
    return 1 if any(r.error for r in repositories) else 0


def write_text(args, benchmark, repositories, now, analysis):
    """The report in the chosen format."""
    files = [*BENCHMARK_FILES.values(), COHORT_FILE.format(benchmark.cohort)]
    report = {
        "tool": "compare_repository.py", "tool_version": VERSION, "generated_at": now.isoformat(),
        "benchmark": {"edition": benchmark.manifest["edition"], "cohort": benchmark.cohort,
                      "categories": benchmark.metrics["categories"], "files": [f"{API}/{path}" for path in files]},
        "repositories": repositories,
        "method_notes": method_notes(benchmark, analysis.lizard, None if args.no_pull_requests else args.since),
        "limits": LIMITS,
        "citation": f"Sparkey AI, SDLC Benchmark: Open SDLC and AI Coding Agent Benchmark, cohort {benchmark.cohort}, "
                    f"edition {benchmark.manifest['edition']}. {PAGE}. Licence: CC BY 4.0.",
    }
    if args.format == "json":
        return json.dumps(unquoted(report), indent=2) + "\n"
    return (to_html if args.format == "html" else to_markdown)(build_blocks(report))


if __name__ == "__main__":
    if sys.argv[1:2] == [WORKER_OPTION]:
        analysis_worker()
    else:
        sys.exit(main())
