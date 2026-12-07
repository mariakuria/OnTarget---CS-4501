"""Issue #10: the editor's Run and Submit really run the code against test cases."""
import re
import shutil
from pathlib import Path

import pytest

from app import judge
from app.problems import PROBLEMS

pytestmark = [pytest.mark.issue(10), pytest.mark.ai_generated]

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

INDEX_HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def _sample_solutions() -> dict[str, str]:
    """The Python solutions behind the page's 'Fill sample' button."""
    block = INDEX_HTML.read_text(encoding="utf-8").split("const SOLUTIONS = {", 1)[1].split("};", 1)[0]
    return dict(re.findall(r"'([\w-]+)': `(.*?)`", block, re.S))


SAMPLES = _sample_solutions()

TWO_SUM_JS = """var twoSum = function(nums, target) {
    const seen = new Map();
    for (let i = 0; i < nums.length; i++) {
        if (seen.has(target - nums[i])) return [seen.get(target - nums[i]), i];
        seen.set(nums[i], i);
    }
};
"""


def run(client, problem_id, code, language="Python", kind="run"):
    return client.post(f"/problems/{problem_id}/{kind}", json={"language": language, "code": code})


def test_every_problem_has_test_cases_whose_samples_match_the_page():
    for pid, problem in PROBLEMS.items():
        spec = judge.TESTS[pid]
        assert len(spec.cases) > spec.sample_count, pid
        for example, case in zip(problem.examples, spec.cases[: spec.sample_count]):
            assert judge._display_input(spec, case) == example.input, pid
            assert judge._compact(case.expected) == example.output, pid


@pytest.mark.parametrize("problem_id", sorted(PROBLEMS))
def test_sample_solutions_are_accepted_on_submit(client, problem_id):
    r = run(client, problem_id, SAMPLES[problem_id], kind="submit")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verdict"] == "Accepted", body
    assert body["passed"] == body["total"] == len(judge.TESTS[problem_id].cases)
    assert body["cases"] == []


def test_starter_code_is_not_accepted(client):
    body = run(client, "two-sum", PROBLEMS["two-sum"].starter_code["Python"], kind="submit").json()
    assert body["verdict"] == "Wrong Answer"
    assert body["passed"] == 0
    assert body["cases"][0]["actual"] == "null"


def test_run_checks_only_the_sample_cases_and_shows_them(client):
    body = run(client, "trap-water", SAMPLES["trap-water"]).json()
    assert body["verdict"] == "Accepted"
    assert body["total"] == 2
    assert [c["input"] for c in body["cases"]] == [e.input for e in PROBLEMS["trap-water"].examples]
    assert all(c["passed"] for c in body["cases"])


def test_wrong_answer_reports_expected_and_actual(client):
    code = "class Solution:\n    def trap(self, height):\n        return 6\n"
    body = run(client, "trap-water", code).json()
    assert body["verdict"] == "Wrong Answer"
    assert body["passed"] == 1
    assert body["cases"][1] == {"input": "height = [4,2,0,3,2,5]", "expected": "9", "actual": "6",
                                "passed": False, "stdout": "", "error": None}


def test_submit_finds_failures_in_hidden_cases_and_shows_only_the_first(client):
    code = "class Solution:\n    def trap(self, height):\n        return {12: 6, 6: 9}.get(len(height), -1)\n"
    body = run(client, "trap-water", code, kind="submit").json()
    assert body["verdict"] == "Wrong Answer"
    assert body["passed"] == 2
    assert body["total"] == len(judge.TESTS["trap-water"].cases)
    assert len(body["cases"]) == 1
    assert body["cases"][0]["input"] == "height = [1]"


def test_answers_that_may_be_in_any_order_are_accepted_either_way(client):
    code = SAMPLES["two-sum"].replace("[seen[target - n], i]", "[i, seen[target - n]]")
    assert run(client, "two-sum", code, kind="submit").json()["verdict"] == "Accepted"


def test_order_still_matters_where_the_problem_says_so(client):
    code = "class Solution:\n    def topKFrequent(self, words, k):\n        return sorted(set(words))[:k]\n"
    assert run(client, "top-k-words", code).json()["verdict"] == "Wrong Answer"


def test_syntax_error_is_a_compile_error_with_the_line(client):
    body = run(client, "two-sum", "class Solution:\n    def twoSum(self, nums, target)\n        pass\n").json()
    assert body["verdict"] == "Compile Error"
    assert "SyntaxError" in body["error"] and "line 2" in body["error"]


def test_missing_method_is_a_compile_error(client):
    body = run(client, "two-sum", "class Solution:\n    pass\n").json()
    assert body["verdict"] == "Compile Error"
    assert "twoSum" in body["error"]


def test_exception_is_a_runtime_error_with_the_line(client):
    code = "class Solution:\n    def twoSum(self, nums, target):\n        return nums[100]\n"
    body = run(client, "two-sum", code).json()
    assert body["verdict"] == "Runtime Error"
    assert "IndexError" in body["cases"][0]["error"] and "line 3" in body["cases"][0]["error"]


def test_print_output_is_captured_per_case(client):
    code = "class Solution:\n    def trap(self, height):\n        print('n =', len(height))\n        return 0\n"
    body = run(client, "trap-water", code).json()
    assert [c["stdout"] for c in body["cases"]] == ["n = 12\n", "n = 6\n"]


def test_printing_cannot_forge_a_result(client):
    code = ('import sys\nclass Solution:\n    def trap(self, height):\n'
            '        sys.__stdout__.write(\'{"ok": true, "result": 6}\\n\')\n        return 0\n')
    assert run(client, "trap-water", code).json()["verdict"] == "Wrong Answer"


def test_infinite_loop_hits_the_time_limit(client, monkeypatch):
    monkeypatch.setattr(judge, "RUN_TIMEOUT_SECONDS", 2)
    code = "class Solution:\n    def trap(self, height):\n        while True: pass\n"
    body = run(client, "trap-water", code).json()
    assert body["verdict"] == "Time Limit Exceeded"
    assert body["cases"][0]["error"].startswith("Time limit exceeded")


def test_process_exit_is_a_runtime_error(client):
    code = "import os\nclass Solution:\n    def trap(self, height):\n        os._exit(3)\n"
    body = run(client, "trap-water", code).json()
    assert body["verdict"] == "Runtime Error"


def test_unreturnable_value_is_a_wrong_answer(client):
    code = "class Solution:\n    def trap(self, height):\n        return object()\n"
    body = run(client, "trap-water", code).json()
    assert body["verdict"] == "Wrong Answer"
    assert body["cases"][0]["actual"].startswith("<object object")


@pytest.mark.parametrize("language", ["Java", "C++"])
def test_unsupported_languages_say_so_instead_of_faking_a_result(client, language):
    r = run(client, "two-sum", PROBLEMS["two-sum"].starter_code[language], language=language)
    assert r.status_code == 501
    assert "isn't supported yet" in r.json()["detail"]


def test_unknown_problem_is_404(client):
    assert run(client, "nope", "pass").status_code == 404


def test_huge_code_is_rejected(client):
    assert run(client, "two-sum", "#" * (judge.MAX_CODE_LENGTH + 1)).status_code == 422


def test_hidden_cases_are_not_part_of_the_problem_page(client):
    body = client.get("/problems/two-sum").json()
    assert "cases" not in body and "tests" not in body


def test_judging_does_not_change_the_plan(client, new_plan):
    run(client, "two-sum", SAMPLES["two-sum"], kind="submit")
    assert client.get(f"/plans/{new_plan['id']}").json()["progress"]["done"] == 0


@needs_node
def test_javascript_solution_is_accepted(client):
    body = run(client, "two-sum", TWO_SUM_JS, language="JavaScript", kind="submit").json()
    assert body["verdict"] == "Accepted", body


@needs_node
def test_javascript_starter_code_is_a_wrong_answer(client):
    body = run(client, "two-sum", PROBLEMS["two-sum"].starter_code["JavaScript"], language="JavaScript").json()
    assert body["verdict"] == "Wrong Answer"
    assert body["cases"][0]["actual"] == "undefined"


@needs_node
def test_javascript_errors_and_console_output(client):
    syntax = run(client, "trap-water", "var trap = function(h) {", language="JavaScript").json()
    assert syntax["verdict"] == "Compile Error" and "SyntaxError" in syntax["error"]

    code = "var trap = function(height) {\n  console.log('len', height.length);\n  return height.nope.x;\n};\n"
    body = run(client, "trap-water", code, language="JavaScript").json()
    assert body["verdict"] == "Runtime Error"
    assert "TypeError" in body["cases"][0]["error"] and "line 3" in body["cases"][0]["error"]
    assert body["cases"][0]["stdout"] == "len 12"


def test_page_runs_code_for_real(client):
    html = client.get("/").text
    assert "/run`" in html or "}/${kind}`" in html
    assert "Simulated" not in html
    assert "58 of 58" not in html
