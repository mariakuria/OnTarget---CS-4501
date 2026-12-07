"""Runs a candidate's code against a problem's test cases.

Python and JavaScript are executed for real in a separate process with a time limit.
Java and C++ are not supported yet and say so instead of pretending.

This is a practice tool, not a hardened sandbox: the child process runs with a
time limit, an empty working directory, a minimal environment and (on Linux/macOS)
CPU and memory limits, but it is not isolated from the host. Do not expose the
judge to untrusted users on a shared server without putting it in a container.
"""
from __future__ import annotations

import functools
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field

from app.problems import PROBLEMS

MAX_CODE_LENGTH = 50_000
RUN_TIMEOUT_SECONDS = 6
SUBMIT_TIMEOUT_SECONDS = 10
MAX_PARALLEL_RUNS = 4
MAX_STDOUT_CHARS = 2_000

SUPPORTED_LANGUAGES = ("Python", "JavaScript")

Verdict = Literal["Accepted", "Wrong Answer", "Runtime Error", "Time Limit Exceeded", "Compile Error"]


class CodeRequest(BaseModel):
    language: str
    code: str = Field(max_length=MAX_CODE_LENGTH)


class CaseResult(BaseModel):
    input: str
    expected: str
    actual: Optional[str] = None
    passed: bool
    stdout: str = ""
    error: Optional[str] = None


class JudgeResult(BaseModel):
    verdict: Verdict
    passed: int
    total: int
    error: Optional[str] = None
    cases: list[CaseResult]


class JudgeUnavailable(Exception):
    """The language can't be run on this server."""


class JudgeBusy(Exception):
    """Too many runs are already in progress."""


# ---------------------------------------------------------------- test cases

@dataclass
class Case:
    args: list[Any]
    expected: Any


def _sorted_list(value):
    return sorted(value) if isinstance(value, list) else value


@dataclass
class Spec:
    fn: str
    params: list[str]
    cases: list[Case]
    sample_count: int = 2  # the first cases match the examples shown on the problem page
    normalize: Callable[[Any], Any] = field(default=lambda v: v)


def _c(*args, expected):
    return Case(list(args), expected)


_BIG_RANGE = list(range(1, 5_001))
_BIG_WALL = [100_000] + [0] * 19_998 + [100_000]

TESTS: dict[str, Spec] = {
    "two-sum": Spec("twoSum", ["nums", "target"], [
        _c([2, 7, 11, 15], 9, expected=[0, 1]),
        _c([3, 2, 4], 6, expected=[1, 2]),
        _c([3, 3], 6, expected=[0, 1]),
        _c([-1, -2, -3, -4, -5], -8, expected=[2, 4]),
        _c([0, 4, 3, 0], 0, expected=[0, 3]),
        _c([1, 5, 9, 13, 2], 15, expected=[3, 4]),
        _c(_BIG_RANGE, 9_999, expected=[4_998, 4_999]),
    ], normalize=_sorted_list),  # "the answer can be in any order"
    "top-k-words": Spec("topKFrequent", ["words", "k"], [
        _c(["i", "love", "leetcode", "i", "love", "coding"], 2, expected=["i", "love"]),
        _c(["the", "day", "is", "sunny", "the", "the", "the", "sunny", "is", "is"], 4,
           expected=["the", "is", "sunny", "day"]),
        _c(["a"], 1, expected=["a"]),
        _c(["b", "a", "c"], 3, expected=["a", "b", "c"]),
        _c(["i", "love", "leetcode", "i", "love", "coding"], 3, expected=["i", "love", "coding"]),
        _c(["aaa", "aa", "a"], 1, expected=["a"]),
        _c(["x", "y", "x", "z", "y", "x"], 2, expected=["x", "y"]),
    ]),
    "merge-intervals": Spec("merge", ["intervals"], [
        _c([[1, 3], [2, 6], [8, 10], [15, 18]], expected=[[1, 6], [8, 10], [15, 18]]),
        _c([[1, 4], [4, 5]], expected=[[1, 5]]),
        _c([[1, 4]], expected=[[1, 4]]),
        _c([[1, 4], [0, 4]], expected=[[0, 4]]),
        _c([[1, 4], [2, 3]], expected=[[1, 4]]),
        _c([[5, 6], [1, 2], [3, 4]], expected=[[1, 2], [3, 4], [5, 6]]),
        _c([[2, 3], [4, 5], [6, 7], [8, 9], [1, 10]], expected=[[1, 10]]),
        _c([[0, 0], [0, 0]], expected=[[0, 0]]),
    ], normalize=_sorted_list),
    "num-islands": Spec("numIslands", ["grid"], [
        _c([["1", "1", "0"], ["0", "1", "0"], ["0", "0", "1"]], expected=2),
        _c([["1", "1", "1"], ["1", "1", "0"], ["0", "0", "0"]], expected=1),
        _c([["0"]], expected=0),
        _c([["1"]], expected=1),
        _c([["1", "0", "1"], ["0", "1", "0"], ["1", "0", "1"]], expected=5),
        _c([["1", "1", "0", "0", "0"], ["1", "1", "0", "0", "0"],
            ["0", "0", "1", "0", "0"], ["0", "0", "0", "1", "1"]], expected=3),
        _c([["1" if (r + c) % 2 == 0 else "0" for c in range(20)] for r in range(20)], expected=200),
        _c([["1"] * 30 for _ in range(30)], expected=1),
    ]),
    "rotting-oranges": Spec("orangesRotting", ["grid"], [
        _c([[2, 1, 1], [1, 1, 0], [0, 1, 1]], expected=4),
        _c([[2, 1, 1], [0, 1, 1], [1, 0, 1]], expected=-1),
        _c([[0, 2]], expected=0),
        _c([[0]], expected=0),
        _c([[1]], expected=-1),
        _c([[2, 2], [1, 1], [0, 0], [2, 0]], expected=1),
        _c([[2, 1, 1], [1, 1, 1], [0, 1, 2]], expected=2),
    ]),
    "meeting-rooms": Spec("minMeetingRooms", ["intervals"], [
        _c([[0, 30], [5, 10], [15, 20]], expected=2),
        _c([[7, 10], [2, 4]], expected=1),
        _c([[1, 5]], expected=1),
        _c([[1, 5], [5, 10]], expected=1),
        _c([[1, 10], [2, 9], [3, 8], [4, 7]], expected=4),
        _c([[9, 10], [4, 9], [4, 17]], expected=2),
        _c([[2, 11], [6, 16], [11, 16]], expected=2),
    ]),
    "trap-water": Spec("trap", ["height"], [
        _c([0, 1, 0, 2, 1, 0, 1, 3, 2, 1, 2, 1], expected=6),
        _c([4, 2, 0, 3, 2, 5], expected=9),
        _c([1], expected=0),
        _c([3, 0, 3], expected=3),
        _c([5, 4, 3, 2, 1], expected=0),
        _c([2, 0, 2, 0, 2], expected=4),
        _c([0, 0, 0], expected=0),
        _c(_BIG_WALL, expected=100_000 * 19_998),
    ]),
}


# ---------------------------------------------------------------- display helpers

def _compact(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _shorten(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[:limit] + f"… ({len(text) - limit} more characters)"


def _display_input(spec: Spec, case: Case) -> str:
    return _shorten(", ".join(f"{name} = {_compact(arg)}" for name, arg in zip(spec.params, case.args)))


def _canonical(spec: Spec, value) -> str:
    try:
        value = spec.normalize(value)
    except Exception:  # e.g. a list of mixed types that can't be sorted
        pass
    return _compact(value)


# ---------------------------------------------------------------- runners

_PY_RUNNER = r'''
import contextlib, io, json, sys, traceback

data = json.loads(sys.stdin.read())
nonce = data["nonce"]
out = sys.stdout
sys.stdin = io.StringIO("")
sys.setrecursionlimit(10000)

def emit(obj):
    out.write(nonce + json.dumps(obj) + "\n")
    out.flush()

def user_error(exc):
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "solution.py"]
    where = f" (line {frames[-1].lineno})" if frames else ""
    return "".join(traceback.format_exception_only(type(exc), exc)).strip() + where

with open("solution.py", encoding="utf-8") as f:
    source = f.read()
try:
    compiled = compile(source, "solution.py", "exec")
except SyntaxError as exc:
    emit({"fatal": f"{type(exc).__name__}: {exc.msg} (line {exc.lineno})"})
    sys.exit(0)

namespace = {"__name__": "solution"}
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        exec(compiled, namespace)
    if "Solution" not in namespace:
        raise NameError("your code must define class Solution")
    if not callable(getattr(namespace["Solution"], data["fn"], None)):
        raise AttributeError(f"class Solution must have a method named {data['fn']}")
except Exception as exc:
    emit({"fatal": user_error(exc)})
    sys.exit(0)

for args in data["cases"]:
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            result = getattr(namespace["Solution"](), data["fn"])(*args)
        try:
            emit({"ok": True, "result": result, "stdout": buf.getvalue()[:%(max_out)d]})
        except (TypeError, ValueError):
            emit({"ok": True, "repr": repr(result), "stdout": buf.getvalue()[:%(max_out)d]})
    except RecursionError as exc:
        emit({"ok": False, "error": "RecursionError: maximum recursion depth exceeded", "stdout": buf.getvalue()[:%(max_out)d]})
    except Exception as exc:
        emit({"ok": False, "error": user_error(exc), "stdout": buf.getvalue()[:%(max_out)d]})
''' % {"max_out": MAX_STDOUT_CHARS}

_JS_RUNNER = r'''
const fs = require("fs");
const vm = require("vm");
const util = require("util");
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const nonce = data.nonce;
const write = (obj) => fs.writeSync(1, nonce + JSON.stringify(obj) + "\n");
const lineOf = (err) => { const m = /solution\.js:(\d+)/.exec(String(err && err.stack)); return m ? ` (line ${m[1]})` : ""; };
const describe = (err) => (err && err.name ? `${err.name}: ${err.message}` : String(err)) + lineOf(err);

let out = [];
console.log = console.info = console.warn = console.error = console.debug =
  (...a) => out.push(a.map((x) => typeof x === "string" ? x : util.inspect(x)).join(" "));

const source = fs.readFileSync("solution.js", "utf8");
let fn;
try {
  vm.runInThisContext(source, { filename: "solution.js" });
  fn = vm.runInThisContext(`typeof ${data.fn} === "function" ? ${data.fn} : undefined`);
  if (typeof fn !== "function") throw new ReferenceError(`your code must define a function named ${data.fn}`);
} catch (err) {
  write({ fatal: describe(err) });
  process.exit(0);
}

for (const args of data.cases) {
  out = [];
  const stdout = () => out.join("\n").slice(0, %(max_out)d);
  try {
    const result = fn(...args);
    if (result === undefined) write({ ok: true, repr: "undefined", stdout: stdout() });
    else write({ ok: true, result, stdout: stdout() });
  } catch (err) {
    write({ ok: false, error: describe(err), stdout: stdout() });
  }
}
''' % {"max_out": MAX_STDOUT_CHARS}


def _limit_resources(cap_memory: bool):  # pragma: no cover - only runs in the child on POSIX
    import resource

    if cap_memory:  # not for Node, whose engine reserves far more address space than it uses
        resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))  # 1 GiB of memory
    resource.setrlimit(resource.RLIMIT_CPU, (SUBMIT_TIMEOUT_SECONDS + 1,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))  # no big files
    os.setsid()


def _command(language: str) -> tuple[list[str], str, str]:
    if language == "Python":
        return [sys.executable, "-I", "runner.py"], _PY_RUNNER, "solution.py"
    if language == "JavaScript":
        node = shutil.which("node")
        if node is None:
            raise JudgeUnavailable("JavaScript can't be run because Node.js isn't installed on this server. "
                                   "Switch to Python to check your code.")
        return [node, "--max-old-space-size=512", "runner.js"], _JS_RUNNER, "solution.js"
    if language in ("Java", "C++"):
        raise JudgeUnavailable(f"Running {language} isn't supported yet. "
                               "Switch to Python or JavaScript to check your code.")
    raise JudgeUnavailable(f"Unknown language: {language}")


def _execute(language: str, code: str, fn: str, cases: list[Case], timeout: float):
    """Run the code once over all cases. Returns (per-case records, fatal error, timed out)."""
    cmd, runner, solution_name = _command(language)
    nonce = "@@" + secrets.token_hex(12) + "@@"
    payload = json.dumps({"nonce": nonce, "fn": fn, "cases": [c.args for c in cases]})
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if os.name == "nt":  # Windows needs these for the interpreter to start
        env.update({k: os.environ[k] for k in ("SYSTEMROOT", "TEMP", "TMP") if k in os.environ})

    with tempfile.TemporaryDirectory(prefix="ontarget-judge-") as workdir:
        with open(os.path.join(workdir, os.path.basename(cmd[-1])), "w", encoding="utf-8") as f:
            f.write(runner)
        with open(os.path.join(workdir, solution_name), "w", encoding="utf-8") as f:
            f.write(code)
        proc = subprocess.Popen(
            cmd, cwd=workdir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            preexec_fn=functools.partial(_limit_resources, language == "Python") if os.name == "posix" else None,
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            stdout, stderr = proc.communicate()

    records, fatal = [], None
    for line in (stdout or "").splitlines():
        if line.startswith(nonce):
            try:
                record = json.loads(line[len(nonce):])
            except json.JSONDecodeError:
                continue
            if "fatal" in record:
                fatal = record["fatal"]
            else:
                records.append(record)
    if not timed_out and fatal is None and len(records) < len(cases):
        # The process died part way, e.g. it ran out of memory or called exit().
        tail = (stderr or "").strip().splitlines()[-1:] or [f"process exited with code {proc.returncode}"]
        records.append({"ok": False, "error": _shorten(tail[0]), "stdout": ""})
    return records, fatal, timed_out


_slots = threading.BoundedSemaphore(MAX_PARALLEL_RUNS)


def judge(problem_id: str, request: CodeRequest, submit: bool) -> JudgeResult:
    """Run the candidate's code. Run checks the sample cases; Submit checks every case."""
    spec = TESTS[problem_id]
    cases = spec.cases if submit else spec.cases[: spec.sample_count]
    _command(request.language)  # fail fast on unsupported languages, before taking a slot
    if not _slots.acquire(timeout=15):
        raise JudgeBusy("The code runner is busy. Try again in a few seconds.")
    try:
        records, fatal, timed_out = _execute(
            request.language, request.code, spec.fn, cases,
            SUBMIT_TIMEOUT_SECONDS if submit else RUN_TIMEOUT_SECONDS,
        )
    finally:
        _slots.release()

    if fatal is not None:
        return JudgeResult(verdict="Compile Error", passed=0, total=len(cases), error=fatal, cases=[])

    results: list[CaseResult] = []
    verdict: Verdict = "Accepted"
    for case, record in zip(cases, records):
        expected = _compact(case.expected)
        if not record["ok"]:
            res = CaseResult(input=_display_input(spec, case), expected=expected, passed=False,
                             stdout=record.get("stdout", ""), error=record["error"])
            verdict = "Runtime Error" if verdict == "Accepted" else verdict
        else:
            if "repr" in record:
                actual, passed = _shorten(record["repr"]), False
            else:
                actual = _shorten(_compact(record["result"]))
                passed = _canonical(spec, record["result"]) == _canonical(spec, case.expected)
            res = CaseResult(input=_display_input(spec, case), expected=expected, actual=actual,
                             passed=passed, stdout=record.get("stdout", ""))
            if not passed and verdict == "Accepted":
                verdict = "Wrong Answer"
        results.append(res)

    error = None
    if len(records) < len(cases) and timed_out:
        limit = SUBMIT_TIMEOUT_SECONDS if submit else RUN_TIMEOUT_SECONDS
        stuck = cases[len(records)]
        results.append(CaseResult(input=_display_input(spec, stuck), expected=_compact(stuck.expected),
                                  passed=False, error=f"Time limit exceeded ({limit} s)"))
        if verdict == "Accepted":
            verdict = "Time Limit Exceeded"
        error = f"Your code took longer than {limit} seconds."

    passed = sum(1 for r in results if r.passed)
    if submit:
        # Like a real judge, Submit only reveals the first failing case.
        results = [next(r for r in results if not r.passed)] if verdict != "Accepted" else []
    return JudgeResult(verdict=verdict, passed=passed, total=len(cases), error=error, cases=results)


assert set(TESTS) == set(PROBLEMS), "every problem needs test cases"
